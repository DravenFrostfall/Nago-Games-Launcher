"""Save locations, backup jobs and restore confirmation."""

import sqlite3
import json
import re
from pathlib import Path

from PyQt6 import sip
from PyQt6.QtCore import QSize, Qt, QTimer
from PyQt6.QtWidgets import (
    QGraphicsOpacityEffect, QDialog, QFrame, QHBoxLayout, QLabel, QMessageBox, QPushButton,
    QSizePolicy, QStackedWidget, QVBoxLayout, QWidget,
)

from ..common import _fmt_stamp_short, NAGO_MANUAL_BACKUPS
from ..logs import _NAGOLog
from .. import editor_data
from ..theme import FIELD_HEIGHT, _t
from ..icons import ON_ACCENT, ph_icon
from ..widgets_base import _HairLine, FixedSlotLabel, NAGOCheckBox, NAGOMessageBox
from ..tools import find_ludusavi
from ..saves import _find_install_dir
from ..saves_ui import (
    raw_approval, raw_plan, raw_versions, _save_path_display, _KIND_LABELS, _SAVE_LIST_CACHE, _SaveListDelegate, _WholeRowsBox,
    ManualBackupWorker, ManualPathsDialog, ManualRestoreWorker, RawBackupPicker,
    RestoreVersionPickerDialog, SaveListView, SaveListWorker, _save_list_group,
)
from .. import backup_engine as _engine
from ..backup_ui import ConfirmButton, MatchBox, run_job
from .. import game_settings
from ..widgets import NAGOChoiceBar, _tight_btn
from .. import tooltips as tips


def _record_backup(gid, result: dict, custom: bool) -> None:
    """Note a new backup's date and size. Apart from the window, which may be
    closed before the backup is done."""
    import datetime as _dt
    n = result.get("fileCount", 0)
    if not gid or not n or result.get("unchanged") or result.get("anyFailed"):
        return
    mb = result.get("totalBytes", 0) / (1024 * 1024)
    try:
        editor_data.update_backup(
            gid, last_backup=result.get("stamp") or _fmt_stamp_short(_dt.datetime.now()),
            backup_location="manual" if custom else "",
            backup_summary=f"{n} file(s) ({mb:.1f} MB)" + (" — manual" if custom else ""))
    except Exception as e:
        _NAGOLog.session(f"[warn] _record_backup: {e}")


def _some_of(items: list, sep: str, most: int = 6) -> str:
    more = len(items) - most
    return sep.join(items[:most]) + (f"{sep}and {more} more" if more > 0 else "")


class GameBackups:
    _bk_busy = None         # the status text while a backup or restore runs ("" = none)

    def _restore_blocked_by_running(self) -> bool:
        """A running game rewrites its saves on its next autosave or on quit,
        so restoring under it is lost work at best. The backups window still
        opens (to look or delete); only the restore itself is refused."""
        if not self._game_running_here():
            return False
        NAGOMessageBox.warning(
            self, "Game Running",
            f"Close \"{self.game.get('name', '')}\" before restoring saves.\n\n"
            "A running game writes its own saves on its next autosave or when "
            "it quits, replacing the ones you restored.")
        return True

    # ── Save Backups card (Ludusavi) ──────────────────────────────────────────
    def _build_backup_card(self):
        """
        Build the Save Backups card (Edit flow, saved entries only).
        Mechanism differs by game type — see ludusavi_roots_for_game(). v1 is
        file-based backups only; registry saves for Proton/GOG are deferred.
        """
        frame = QFrame()
        frame.setObjectName("settingsSection")
        frame.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._bk_card_frame = frame
        v = QVBoxLayout(frame)
        v.setContentsMargins(12, 10, 12, 12)
        v.setSpacing(8)

        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        self._bk_title_lbl = self._section_label("Save Backups")
        title_row.addWidget(self._bk_title_lbl)
        title_row.addStretch()
        # Ludusavi availability reads as state, not as an event, so it lives in
        # a pill rather than consuming the status line (which the busy text
        # needs). Hidden while ludusavi is present — the normal case.
        self._bk_lud_pill = QLabel("")
        self._bk_lud_pill.setObjectName("settingsPill")
        self._bk_lud_pill.hide()
        title_row.addWidget(self._bk_lud_pill)
        v.addLayout(title_row)

        # Manual / on-exit backup state as two stat tiles, two lines each:
        #   Manual                 2 backups
        #   10-Dec-2026 21:41  ·  9.0 MB
        # _bk_manual_lbl / _bk_auto_lbl are the second line (date, "None yet",
        # or a backup/restore result flash); the count sits top right.
        self._bk_detail_ss = (f"color: {_t('#d4d4d8', '#3f3f46')}; font-size: 14px;"
                              " background: transparent;")
        self._bk_manual_lbl = QLabel("")
        self._bk_auto_lbl = QLabel("")
        self._bk_manual_cnt = QLabel("")
        self._bk_auto_cnt = QLabel("")
        for _l in (self._bk_manual_lbl, self._bk_auto_lbl):
            _l.setStyleSheet(self._bk_detail_ss)
        for _l in (self._bk_manual_cnt, self._bk_auto_cnt):
            _l.setStyleSheet(f"color: {_t('#fafafa', '#18181b')}; font-size: 14px;"
                             " font-weight: 600; background: transparent;")

        def _bk_tile(caption: str, value_lbl: QLabel, count_lbl: QLabel) -> QFrame:
            t = QFrame()
            # Same frame style as the Playtime / Last session stats in the
            # header: filled background, 6px radius, no border.
            t.setObjectName("statWidget")
            t.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
            tv = QVBoxLayout(t)
            tv.setContentsMargins(12, 8, 12, 9)
            tv.setSpacing(2)
            top = QHBoxLayout()
            top.setContentsMargins(0, 0, 0, 0)
            cap = QLabel(caption)
            cap.setStyleSheet(f"color: {_t('#a1a1aa', '#52525b')}; font-size: 14px;"
                              " background: transparent;")
            top.addWidget(cap)
            top.addStretch(1)
            top.addWidget(count_lbl)
            tv.addLayout(top)
            tv.addWidget(value_lbl)
            return t

        # Tiles and busy-status are two pages of one stack rather than two
        # widgets that show/hide. Hiding the 59px tiles row to reveal a 20px
        # status label collapsed the card 195 -> 158 mid-backup and threw the
        # button row 37px up the dialog. A plain QStackedWidget sizes to its
        # tallest page, so the slot holds its geometry and only the content
        # swaps. (Deliberately NOT _AdaptiveStack — that sizes to the current
        # page, which is exactly the jump being fixed.)
        self._bk_state_stack = QStackedWidget()
        self._bk_state_stack.setObjectName("bkStateStack")

        self._bk_tiles_row = QWidget()
        _tiles = QHBoxLayout(self._bk_tiles_row)
        _tiles.setContentsMargins(0, 0, 0, 0)
        _tiles.setSpacing(8)
        _tiles.addWidget(_bk_tile("Manual", self._bk_manual_lbl, self._bk_manual_cnt), 1)
        _tiles.addWidget(_bk_tile("On exit", self._bk_auto_lbl, self._bk_auto_cnt), 1)
        self._bk_state_stack.addWidget(self._bk_tiles_row)

        # Busy/prompt status — page 2 of the stack.
        self._bk_status = FixedSlotLabel("")
        self._bk_status.setObjectName("bkInfo")
        self._bk_status.setWordWrap(True)
        self._bk_status.setAlignment(Qt.AlignmentFlag.AlignLeft
                                     | Qt.AlignmentFlag.AlignVCenter)
        self._bk_state_stack.addWidget(self._bk_status)

        self._bk_state_stack.setCurrentWidget(self._bk_tiles_row)
        v.addWidget(self._bk_state_stack)

        gt = (self.game.get("game_type") or "").strip()
        if gt in ("proton", "gog"):
            _bk_tip = tips.BK_FILES_ONLY
        elif gt == "steam":
            _bk_tip = tips.BK_STEAM_CLOUD
        else:
            _bk_tip = tips.BK_LINUX

        # ── Toggles ──────────────────────────────────────────────────────────
        # Off the title row: three elements competing for one line is what made
        # the header cramped. The detail lives in tooltips — the subtitle under
        # each box read as noise once the labels were made self-explanatory.
        # No divider above these: the layout spacing already separates state
        # (tiles) from settings (toggles) without spending a rule on it.
        # Both toggles share one row. The labels are short because two full
        # sentences don't fit 377px side by side — the detail moved into the
        # tooltips. Left-packed at natural width rather than stretched into
        # equal halves: NAGOCheckBox toggles on a click anywhere in its own
        # rect, so padding them out would create a wide dead zone that flips
        # the box.
        # Two switches side by side, each with its description.
        _cb_row = QHBoxLayout()
        _cb_row.setContentsMargins(0, 4, 0, 0)
        _cb_row.setSpacing(12)

        self._bk_use_ludusavi_cb = NAGOCheckBox("Use Ludusavi")
        self._bk_use_ludusavi_cb.setChecked(bool(self.game.get("use_ludusavi", 1)))
        self._bk_use_ludusavi_cb.setToolTip(
            tips.BK_LUDUSAVI
        )
        self._bk_use_ludusavi_cb.setSwitch("")
        # Shown as a choice, not a switch: "off" read as "no backups" when it
        # really means "back up my own folders". The checkbox stays (hidden)
        # as the setting every code path reads and the auto-switch flips.
        self._bk_source_bar = NAGOChoiceBar(
            ("Ludusavi", "Custom paths"), 0 if self._bk_use_ludusavi_cb.isChecked() else 1)
        self._bk_source_bar.changed.connect(
            lambda k: self._bk_use_ludusavi_cb.setChecked(k == 0))
        self._bk_use_ludusavi_cb.toggled.connect(
            lambda on: self._bk_source_bar.setCurrent(0 if on else 1))
        self._bk_use_ludusavi_cb.setParent(frame)
        self._bk_use_ludusavi_cb.hide()
        _cb_row.addWidget(self._bk_source_bar, 1, Qt.AlignmentFlag.AlignVCenter)

        self._bk_auto_cb = NAGOCheckBox("Back up on exit")
        self._bk_auto_cb.setChecked(bool(self.game.get("auto_backup", 0)))
        self._bk_auto_cb.setToolTip(
            tips.BK_AUTO
        )
        self._bk_auto_cb.setSwitch("")
        v.addLayout(_cb_row)     # Save paths joins this row below, once built
        _bk_sep = _HairLine()
        _bk_sep.setFrameShape(QFrame.Shape.HLine)
        _bk_sep.setObjectName("dialogSepFlush")
        v.addSpacing(4)
        v.addWidget(_bk_sep)
        v.addSpacing(4)

        # Buttons row — three labelled buttons sharing the row in equal thirds.
        # Their natural sizeHints total more than the ~377px available inside a
        # 409px card, so each is added with stretch 1 (equal share, allowed to
        # shrink) and the QSS horizontal padding is overridden to a compact
        # value. Measured against fontMetrics so no label clips at that width.
        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        _BK_BTN_CSS = "padding-left: 8px; padding-right: 8px;"
        self._bk_backup_btn = QPushButton("  Back up")
        self._bk_backup_btn.setIcon(ph_icon("floppy-disk", 18, ON_ACCENT))
        self._bk_backup_btn.setIconSize(QSize(18, 18))
        self._bk_backup_btn.setObjectName("primary")
        self._bk_backup_btn.setStyleSheet(_BK_BTN_CSS)
        self._bk_backup_btn.setMinimumWidth(0)
        self._bk_backup_btn.setToolTip(_bk_tip)
        self._bk_backup_btn.clicked.connect(self._on_backup_now)
        self._bk_restore_btn = QPushButton("  Show backups")
        self._bk_restore_btn.setIcon(ph_icon("clock", 18))
        self._bk_restore_btn.setIconSize(QSize(18, 18))
        self._bk_restore_btn.setObjectName("secondary")
        self._bk_restore_btn.setStyleSheet(_BK_BTN_CSS)
        self._bk_restore_btn.setMinimumWidth(0)
        self._bk_restore_btn.setToolTip(tips.BK_SHOW)
        self._bk_restore_btn.clicked.connect(self._on_restore)
        self._bk_edit_paths_btn = QPushButton("  Save paths")
        self._bk_edit_paths_btn.setIcon(ph_icon("folder-simple", 18))
        self._bk_edit_paths_btn.setIconSize(QSize(18, 18))
        self._bk_edit_paths_btn.setObjectName("secondary")
        self._bk_edit_paths_btn.setStyleSheet(_BK_BTN_CSS)
        # Match the Ludusavi field so swapping sources never moves the rows below.
        _tight_btn(self._bk_edit_paths_btn, FIELD_HEIGHT)
        self._bk_edit_paths_btn.setMinimumWidth(0)
        self._bk_edit_paths_btn.setToolTip(tips.BK_PATHS_EDIT)
        self._bk_edit_paths_btn.clicked.connect(self._on_edit_manual_paths)
        # Re-run the card's visibility logic when Use Ludusavi is toggled, so the
        # "Set save paths…/Edit paths…" button surfaces the instant the box is
        # unchecked (manual becomes the only mode). Connected AFTER the initial
        # setChecked above, so it never fires during construction. The manifest-
        # miss auto-disable rides the same toggled signal.
        self._bk_use_ludusavi_cb.toggled.connect(lambda _: self._refresh_backup_card())
        # One row per topic. Top: where saves come from, with Save paths
        # beside Custom paths, the mode it sets up (greyed out under
        # Ludusavi, which reads right next to that choice). Bottom: backing
        # up: Back up and Show backups on the left, Back up on exit on the
        # right. All three buttons one width: the widest label's own.
        _bw = max(b.sizeHint().width() for b in
                  (self._bk_backup_btn, self._bk_restore_btn, self._bk_edit_paths_btn))
        for _b in (self._bk_backup_btn, self._bk_restore_btn, self._bk_edit_paths_btn):
            _b.setFixedWidth(_bw)
        # The choice keeps the Manual tile's width (equal halves, the tiles'
        # 8 px gap); Save paths ends at the On exit tile's right edge.
        _cb_row.setSpacing(8)
        _sp_half = QWidget()
        _sp_half.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        _sp_lay = QHBoxLayout(_sp_half)
        _sp_lay.setContentsMargins(0, 0, 0, 0)
        _sp_lay.setSpacing(8)
        # Ludusavi picked: the match box (+ its ? / ✓). Custom paths picked:
        # the Save paths button, right-aligned by the spacer. One or the
        # other shows (_bk_sync_slot).
        self._bk_match_box = MatchBox()
        self._bk_match_box.set_items("", [], "No match yet, pick a game", tips.BK_MATCH_BOX)
        self._bk_match_box.title_chosen.connect(self._bk_pick_title)
        self._bk_match_box.own_folders_requested.connect(self._bk_use_own_folders)
        self._bk_match_box.closed.connect(self._bk_dropdown_closed)
        self._bk_match_box.suggestions_changed.connect(
            lambda sg: self._bk_db_write(suggestions=json.dumps([list(x) for x in sg])))
        self._bk_match_box.set_game(self._bk_live_game)
        self._bk_backup_after_pick = False
        self._bk_confirm_btn = ConfirmButton()
        self._bk_confirm_btn.confirm_requested.connect(self._bk_confirm_match)
        self._bk_paths_spacer = QWidget()
        self._bk_paths_spacer.setSizePolicy(QSizePolicy.Policy.Expanding,
                                            QSizePolicy.Policy.Preferred)
        _sp_lay.addWidget(self._bk_match_box, 1, Qt.AlignmentFlag.AlignVCenter)
        _sp_lay.addWidget(self._bk_confirm_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        _sp_lay.addWidget(self._bk_paths_spacer, 1)
        _sp_lay.addWidget(self._bk_edit_paths_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self._bk_match = None           # last engine.match() result (suggestions)
        self._bk_matching = False       # a match job is running
        self._bk_match_tried = False    # matched once this dialog (no re-run loop)
        self._bk_vers = None            # engine.versions() for the current title
        self._bk_vers_title = None
        self._bk_vers_job = False
        # Exact halves, like the tiles above: neither side's content may take
        # room from the other.
        for _w in (self._bk_source_bar, _sp_half):
            _w.setSizePolicy(QSizePolicy.Policy.Ignored, _w.sizePolicy().verticalPolicy())
        _cb_row.addWidget(_sp_half, 1)
        btn_row.addWidget(self._bk_backup_btn)
        btn_row.addWidget(self._bk_restore_btn)
        btn_row.addStretch(1)
        btn_row.addWidget(self._bk_auto_cb, 0, Qt.AlignmentFlag.AlignVCenter)
        v.addLayout(btn_row)

        # ── Save locations ────────────────────────────────────────────────
        # Fills the rest of the card. Built empty; the first scan runs when
        # the tab is first shown (_bk_list_ensure), not when the dialog opens.
        v.addSpacing(6)
        _ls = QLabel("SAVE LOCATIONS")
        _ls.setObjectName("sectionLabel")
        # Refresh list feedback, right of the heading: "Checking…", then
        # "Updated" / "Up to date" for a moment.
        self._bk_list_flash = QLabel("")
        self._bk_list_flash.setStyleSheet("font-size: 13px; background: transparent;")
        _ls_row = QHBoxLayout()
        _ls_row.setContentsMargins(0, 0, 0, 0)
        _ls_row.addWidget(_ls)
        _ls_row.addStretch(1)
        _ls_row.addWidget(self._bk_list_flash)
        # A smaller heading gap leaves room for an eighth whole row at EDIT_H.
        locations = QVBoxLayout()
        locations.setSpacing(6)
        locations.addLayout(_ls_row)
        self._bk_list_stack = QStackedWidget()
        self._bk_list = SaveListView()
        self._bk_list.refresh_requested.connect(self._bk_list_refresh)
        self._bk_has_backups = False
        self._bk_list_empty = False
        self._bk_list_msg = FixedSlotLabel("")
        self._bk_list_msg.setObjectName("bkInfo")
        self._bk_list_msg.setWordWrap(True)
        self._bk_list_msg.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self._bk_list_stack.addWidget(_WholeRowsBox(self._bk_list, _SaveListDelegate.ROW_H))
        self._bk_list_stack.addWidget(self._bk_list_msg)
        self._bk_list_stack.setCurrentWidget(self._bk_list_msg)
        # Reserve two rows and scroll inside the list so Steam launch options still fit.
        self._bk_list_stack.setMinimumHeight(2 * _SaveListDelegate.ROW_H + 2)
        locations.addWidget(self._bk_list_stack, 1)
        v.addLayout(locations, 1)
        self._bk_list_key = None        # key of what the list shows now
        self._bk_list_seen = False      # tab shown at least once
        self._bk_list_job = 0           # newest scan; older results are dropped

        frame.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding,
        )
        frame.setParent(self._park)
        # Tools have no save games — ludusavi looks entries up by name in its
        # GAME manifest, so this card cannot function for a tool. Built-but-
        # hidden (not skipped): the save path reads these widgets.
        if self._entity == "tool":
            frame.setVisible(False)

        self._refresh_backup_card()
        # A QStackedWidget sizes to its TALLEST page, so one long word-wrapped
        # status message would permanently inflate the slot (measured 59 -> 80)
        # and the card would never shrink back. Pin the slot to the tiles page,
        # whose structure is fixed (caption + value + timestamp) and whose
        # height therefore doesn't vary with the text it holds. Measured AFTER
        # the refresh above, because an unpopulated tile hints 1px shorter than
        # a populated one and pinning to that clips it. Derived from the widget
        # rather than hardcoded, so it follows font and theme changes.
        self._bk_state_stack.setFixedHeight(self._bk_tiles_row.sizeHint().height())

    def _bk_db_read(self) -> tuple:
        """Return (ludusavi_title, last_manual, backup_location, manual_summary,
                   last_auto, auto_summary)."""
        gid = self.game.get("id")
        if not gid:
            return "", "", "", "", "", ""
        try:
            row = editor_data.backup_summary(gid)
            if row:
                return tuple(v or "" for v in row)
        except Exception as e:
            _NAGOLog.session(f"[warn] _bk_db_read: {e}")
        return "", "", "", "", "", ""

    def _bk_db_write(self, **changes):
        gid = self.game.get("id")
        if not gid:
            return
        try:
            editor_data.update_backup(gid, **changes)
        except Exception as e:
            _NAGOLog.session(f"[warn] _bk_db_write: {e}")

    # ── Save locations list ───────────────────────────────────────────────────

    def _bk_list_key_now(self) -> tuple:
        """Everything that changes what the list would show. Same key → the
        cached list is still right; a new one (played since, backed up, other
        paths or title, Use Ludusavi flipped, exe edited) → scan again."""
        lud = bool(self._bk_use_ludusavi_cb.isChecked())
        row = ("",) * 5
        try:
            r = editor_data.backup_list_key(self.game.get("id"))
            if r:
                row = tuple(x or "" for x in r)
        except Exception as e:
            _NAGOLog.session(f"[warn] _bk_list_key_now: {e}")
        return (lud, bool(find_ludusavi()) if lud else False,
                self._current_exe_from_ui() or (self.game.get("exe_path") or "")) + row

    def _bk_set_backup_availability(self, available: bool):
        self._bk_has_backups = available
        self._bk_restore_btn.setEnabled(available)
        # The save scan and the backup search can finish in either order.
        if self._bk_list_empty:
            self._bk_list_note(None)

    def _bk_list_note(self, text: str | None):
        self._bk_list_empty = text is None
        if self._bk_list_empty:
            text = ("No save files found for this game, but backups are available."
                    if self._bk_has_backups else "No save files found yet.")
        self._bk_list_msg.setText(text)
        self._bk_list_stack.setCurrentWidget(self._bk_list_msg)

    def _bk_list_showing_rows(self) -> bool:
        return self._bk_list_stack.currentWidget() is self._bk_list.parentWidget()

    def _bk_list_refresh(self):
        """Right-click → Refresh list: rescan, with the list dimmed and
        "Checking…" by the heading until the result is in."""
        self._bk_refreshing = True
        self._bk_list_scanning = False
        self._bk_list_say("Checking…", _t("#a1a1aa", "#52525b"), 0)
        fx = QGraphicsOpacityEffect(self._bk_list_stack)
        fx.setOpacity(0.45)
        self._bk_list_stack.setGraphicsEffect(fx)
        self._bk_list_load(force=True)
        if not self._bk_list_scanning:      # nothing to scan (no match, no paths…)
            self._bk_list_refresh_end("")

    def _bk_list_refresh_end(self, text: str):
        self._bk_refreshing = False
        self._bk_list_stack.setGraphicsEffect(None)
        self._bk_list_say(text, _t("#4ade80", "#16a34a"), 2500)

    def _bk_list_say(self, text: str, col: str, ms: int):
        lbl = self._bk_list_flash
        lbl.setText(text)
        lbl.setStyleSheet(f"color: {col}; font-size: 13px; background: transparent;")
        t = getattr(self, "_bk_list_say_timer", None)
        if t is None:
            t = self._bk_list_say_timer = QTimer(self)
            t.setSingleShot(True)
            t.timeout.connect(lambda: self._bk_list_flash.setText(""))
        t.stop()
        if text and ms:
            t.start(ms)

    def _bk_list_wait(self, text: str):
        """A rescan started. With rows already on screen they stay there until
        the result arrives: swapping them for a one-line note made the box
        shrink, then grow back with every folder closed."""
        self._bk_list_scanning = True
        if not self._bk_list_showing_rows():
            self._bk_list_note(text)

    def _bk_list_show(self, kind: str, payload):
        if kind == "msg":
            self._bk_list_note(payload)
        elif not payload:
            self._bk_list_note(None)
        else:
            self._bk_list_empty = False
            lst = self._bk_list
            if (self._bk_list_showing_rows()
                    and payload == getattr(self, "_bk_list_rows_shown", None)):
                return                      # same saves: leave the list alone
            # Rebuilt in place, keeping the open folders and scroll position.
            opened = set()
            for i in range(lst.topLevelItemCount()):
                it = lst.topLevelItem(i)
                if it.isExpanded():
                    opened.add((it.data(0, Qt.ItemDataRole.UserRole) or {}).get("path"))
            scroll = lst.verticalScrollBar().value()
            exe = self._current_exe_from_ui() or (self.game.get("exe_path") or "")
            inst = (self.game.get("install_dir") or "").strip() or (_find_install_dir(exe) if exe else "")
            lst.setUpdatesEnabled(False)
            try:
                lst.set_rows(payload, inst)
                for i in range(lst.topLevelItemCount()):
                    it = lst.topLevelItem(i)
                    if (it.data(0, Qt.ItemDataRole.UserRole) or {}).get("path") in opened:
                        it.setExpanded(True)
                lst.verticalScrollBar().setValue(scroll)
            finally:
                lst.setUpdatesEnabled(True)
            self._bk_list_rows_shown = payload
            self._bk_list_stack.setCurrentWidget(lst.parentWidget())

    def _bk_list_done(self, job: int, key: tuple, kind: str, payload):
        if job != self._bk_list_job:
            return                                  # a newer scan replaced this one
        _SAVE_LIST_CACHE[self.game.get("id")] = (key, kind, payload)
        self._bk_list_scanning = False
        try:
            before = getattr(self, "_bk_list_rows_shown", None)
            self._bk_list_show(kind, payload)
            if getattr(self, "_bk_refreshing", False):
                same = kind == "rows" and payload == before
                self._bk_list_refresh_end("" if kind == "msg" else
                                          "Up to date" if same else "Updated")
        except RuntimeError:
            pass

    def _bk_list_start(self, worker, job: int, key: tuple):
        keep = self.__dict__.setdefault("_bk_list_workers", set())
        keep.add(worker)
        worker.done.connect(lambda rows, j=job, k=key: self._bk_list_done(j, k, "rows", rows))
        worker.failed.connect(lambda _m, j=job, k=key: self._bk_list_done(
            j, k, "msg", "Couldn't list the saves. Try Refresh list (right-click)."))
        worker.finished.connect(lambda w=worker: keep.discard(w))
        worker.start()

    def _bk_list_load(self, force: bool = False):
        """Fill the list from the cache, or scan once in the background."""
        if self._entity == "tool" or not hasattr(self, "_bk_list"):
            return
        gid = self.game.get("id")
        if not gid:
            self._bk_list_note("Save locations show here once the game is added.")
            return
        key = self._bk_list_key_now()
        if not force and key == self._bk_list_key:
            return
        self._bk_list_key = key
        cached = _SAVE_LIST_CACHE.get(gid)
        if not force and cached and cached[0] == key:
            self._bk_list_show(cached[1], cached[2])
            return
        self._bk_list_job += 1
        job = self._bk_list_job
        live_exe = key[2]
        game = dict(self.game, exe_path=live_exe) if live_exe else dict(self.game)
        if not key[0]:
            paths = self._load_custom_paths()
            if not paths:
                self._bk_list_note("No save paths set yet. Pick them with Save paths.")
                return
            self._bk_list_wait("Reading save paths…")
            self._bk_list_start(SaveListWorker(game, manual=paths), job, key)
            return
        if not key[1]:
            self._bk_list_note("Install Ludusavi to see where this game saves.")
            return
        stored = key[3]
        if stored:
            self._bk_list_wait("Looking for saves…")
            run_job(_engine.preview, game, stored,
                    on_done=lambda files, j=job, k=key: self._bk_list_done(
                        j, k, "rows", _save_list_group(files.items())),
                    on_failed=lambda m, j=job, k=key: self._bk_list_done(j, k, "msg", m))
            return
        if self._bk_match_tried:
            self._bk_list_note("No match yet. Click the box above to pick the game.")
            return
        # First visit with no match: find one in the background. Writing the
        # title changes the list key, so the refresh that follows previews it.
        self._bk_match_tried = True
        self._bk_matching = True
        self._bk_list_note("Finding this game in Ludusavi’s list…")
        self._bk_sync_slot()

        def _matched(m, g=game):
            self._bk_matching = False
            self._bk_match = m
            self._bk_db_write(suggestions=json.dumps(list(m.suggestions)))
            if m.title:
                self._bk_db_write(title=m.title, confirmed=0)
            try:
                self._bk_list_key = None
                self._refresh_backup_card()
            except RuntimeError:
                pass

        def _match_failed(msg):
            self._bk_matching = False
            try:
                self._bk_list_note(msg)
                self._bk_sync_slot()
            except RuntimeError:
                pass
        run_job(_engine.match, game, on_done=_matched, on_failed=_match_failed)

    def _bk_match_state(self) -> tuple:
        """(ludusavi_title, confirmed) from the DB."""
        try:
            r = editor_data.backup_match(self.game.get("id"))
            if r:
                return (r[0] or "").strip(), bool(r[1])
        except Exception as e:
            _NAGOLog.session(f"[warn] _bk_match_state: {e}")
        return "", False

    def _bk_lud_mode(self) -> bool:
        return (self._bk_use_ludusavi_cb.isChecked()
                if hasattr(self, "_bk_use_ludusavi_cb") else True)

    def _bk_sync_slot(self, installed=None):
        """The slot right of Ludusavi / Custom paths, and the Back up on exit
        gate: on only with a confirmed match (Ludusavi) or with save paths set
        (Custom paths)."""
        lud = self._bk_lud_mode()
        title, confirmed = self._bk_match_state()
        if installed is None:
            installed = bool(find_ludusavi())
        has_paths = not lud and bool(self._load_custom_paths())
        for w in (self._bk_match_box, self._bk_confirm_btn):
            w.setVisible(lud)
        self._bk_paths_spacer.setVisible(not lud)
        self._bk_edit_paths_btn.setVisible(not lud)
        if lud:
            box = self._bk_match_box
            if self._bk_matching:
                box.set_items("", [], "Finding a match…", tips.BK_MATCH_BOX)
            elif title:
                tip = f"{title}\n\n{tips.BK_MATCH_BOX}"
                m = self._bk_match
                if not confirmed and m is not None and m.title == title and not m.strong:
                    tip = f"{title}\n\n{tips.BK_MATCH_WEAK}"
                box.set_items(title, self._bk_suggestions(), "", tip)
            else:
                box.set_items("", self._bk_suggestions(), "No match yet, pick a game",
                              tips.BK_MATCH_BOX)
            self._bk_match_box.setEnabled(not self._bk_matching and installed
                                          and bool(self.game.get("id")))
            self._bk_confirm_btn.setVisible(bool(title) and not self._bk_matching)
            self._bk_confirm_btn.set_confirmed(confirmed)
        else:
            self._bk_edit_paths_btn.setEnabled(True)
            self._bk_edit_paths_btn.setToolTip(tips.BK_PATHS_EDIT if has_paths else tips.BK_PATHS_SET)
        if hasattr(self, "_bk_auto_cb"):
            enabled = game_settings.auto_backup_available(
                ludusavi=lud, installed=installed, title=title, confirmed=confirmed,
                has_paths=has_paths, checked=self._bk_auto_cb.isChecked())
            self._bk_auto_cb.setEnabled(enabled)
            self._bk_auto_cb.setToolTip(tips.BK_AUTO if enabled else
                                        tips.BK_AUTO_NEEDS_MATCH if lud else tips.BK_AUTO_NEEDS_PATHS)

    def _bk_kick_versions(self, title: str):
        """List this title's backups once (cached until a backup / restore /
        delete clears it), then refresh the tiles."""
        if self._bk_vers_job or not self.game.get("id"):
            return
        self._bk_vers_job = True
        generation = getattr(self, "_bk_generation", 0)

        def _got(vs, t=title):
            self._bk_vers_job = False
            if generation == getattr(self, "_bk_generation", 0):
                self._bk_vers, self._bk_vers_title = list(vs), t
            try:
                self._refresh_backup_card()
            except RuntimeError:
                pass

        def _fail(msg):
            _NAGOLog.session(f"[backup] Could not list versions: {msg}")
            _got([])
        run_job(_engine.versions_for_restore, dict(self.game), title, on_done=_got, on_failed=_fail)

    def _bk_forget_versions(self):
        self._bk_generation = getattr(self, "_bk_generation", 0) + 1
        self._bk_vers, self._bk_vers_title = None, None

    def _refresh_backup_card(self):
        self._refresh_backup_tiles()
        if self._bk_busy is not None:
            # Switching the source or a finished listing refreshes the card too.
            # Neither ends the backup or restore that is running.
            self._bk_backup_btn.setEnabled(False)
            self._bk_restore_btn.setEnabled(False)
            if self._bk_busy:
                self._bk_show_status(self._bk_busy)

    def _refresh_backup_tiles(self):
        if getattr(self, "_bk_list_seen", False):
            self._bk_list_load()
        installed = bool(find_ludusavi())
        lud = self._bk_lud_mode()
        self._bk_sync_slot(installed)
        raw = self._raw_versions()
        raw_ok = bool(raw)
        if not installed and lud:
            self._bk_lud_pill.setText("Not installed")
            self._bk_lud_pill.setProperty("pillState", "warn")
            self._bk_lud_pill.style().unpolish(self._bk_lud_pill)
            self._bk_lud_pill.style().polish(self._bk_lud_pill)
            self._bk_lud_pill.setFixedHeight(20)
            self._bk_lud_pill.show()
            self._bk_status.setText("Install Ludusavi from Settings to back up saves.")
            self._bk_state_stack.setCurrentWidget(self._bk_status)
            self._bk_backup_btn.setEnabled(False)
            self._bk_set_backup_availability(raw_ok)
            return
        self._bk_lud_pill.hide()
        self._bk_state_stack.setCurrentWidget(self._bk_tiles_row)
        self._bk_backup_btn.setEnabled(not self._bk_matching)

        title, last_manual, _loc, manual_summary, last_auto, auto_summary = self._bk_db_read()
        vs = None
        if installed and self.game.get("id"):
            if self._bk_vers is not None and self._bk_vers_title != title:
                self._bk_forget_versions()
            vs = self._bk_vers
            if vs is None:
                self._bk_kick_versions(title)
        if raw and not lud:
            vs = raw

        def _tile(lbl, cnt, kind, last, summary):
            mine = [v for v in (vs or []) if v["kind"] == kind]
            size = self._bk_size_from_summary(summary)
            if mine:
                n = len(mine)
                newest = mine[0]["when"]
                stamp = _fmt_stamp_short(newest) if newest else (last or "")
                cnt.setText(f"{n} backup{'s' if n != 1 else ''}")
                lbl.setText(f"{stamp}  ·  {size}" if (size and stamp == last) else stamp)
            elif vs is None and title and last:
                cnt.setText("")                   # still listing
                lbl.setText(last)
            else:
                cnt.setText("")
                lbl.setText("None yet")
            lbl.show()
        _tile(self._bk_manual_lbl, self._bk_manual_cnt, "manual", last_manual, manual_summary)
        _tile(self._bk_auto_lbl, self._bk_auto_cnt, "auto", last_auto, auto_summary)

        self._bk_set_backup_availability(bool(vs) or raw_ok)

        # A flash owns the manual tile until its timer runs out.
        _ft = getattr(self, "_bk_flash_timer", None)
        if _ft is not None and _ft.isActive():
            self._bk_manual_lbl.setText(getattr(self, "_bk_flash_text", ""))
            self._bk_manual_lbl.setStyleSheet(self._bk_detail_ss + (
                f"color: {getattr(self, '_bk_flash_col', '')}; font-weight: 600;"))
            self._bk_manual_lbl.setToolTip(getattr(self, "_bk_flash_tip", ""))
            self._bk_manual_lbl.show()

    # ── Match: confirm / pick ─────────────────────────────────────────────────

    def _bk_confirm_match(self):
        title, _c = self._bk_match_state()
        if not title:
            return
        self._bk_db_write(confirmed=1)
        self._bk_forget_versions()
        _NAGOLog.session(f"[backup] match confirmed: {self.game.get('name')!r} -> {title!r}")
        self._refresh_backup_card()

    def _bk_live_game(self) -> dict:
        """The game as the dialog has it now (an edited exe counts)."""
        live = self._current_exe_from_ui()
        return dict(self.game, exe_path=live) if live else dict(self.game)

    def _bk_dropdown_closed(self):
        # Back up asked for a match first; closing without a pick drops it.
        # A pick is queued before the close, so it runs first and sees the flag.
        QTimer.singleShot(0, lambda: setattr(self, "_bk_backup_after_pick", False))

    def _bk_pick_title(self, title: str, files: int = -1):
        """A game picked from the dropdown. A pick with saves found is a
        confirmation (✓). One with no saves found stays a guess (?): most
        likely a mis-click, and confirming it would let Back up on exit run
        a backup that takes nothing. Clicking the ? still confirms it (a game
        not played yet). Unknown count (-1): your choice, so confirmed."""
        if not title or not self.game.get("id"):
            return
        cur, was = self._bk_match_state()
        confirmed = 0 if files == 0 else 1
        if title == cur and was:
            return              # already the confirmed match: nothing changes
        self._bk_db_write(title=title, confirmed=confirmed)
        _NAGOLog.session(f"[backup] match picked: {self.game.get('name')!r} -> {title!r} "
                         f"({files} files, {'confirmed' if confirmed else 'not confirmed'})")
        self._bk_forget_versions()
        self._bk_list_key = None
        self._refresh_backup_card()
        if self._bk_backup_after_pick:
            self._bk_backup_after_pick = False
            QTimer.singleShot(0, self._on_backup_now)

    def _bk_use_own_folders(self):
        """None of Ludusavi's games: switch to Custom paths."""
        self._bk_use_ludusavi_cb.setChecked(False)
        if not self._load_custom_paths():
            self._open_manual_paths_dialog(after_accept="edit")

    def _bk_suggestions(self) -> list:
        """The stored guesses [(title, save files)], best first."""
        try:
            r = editor_data.backup_suggestions(self.game.get("id"))
            data = json.loads((r[0] if r else "") or "[]")
            return [(str(t), int(n)) for t, n in data if t]
        except Exception:
            return []

    @staticmethod
    def _bk_size_from_summary(summary: str) -> str:
        """Extract a compact size from a stored backup summary.

        Summaries are written as 'N file(s) (X.Y MB)' (plus ' — manual' for the
        raw-copy path). Returns 'X.Y MB', rolling over to GB past 1024 so the
        string can't outgrow the tile — '1234.5 MB' measures 175px against 164px
        of room, where '1.2 GB' measures well under. Empty string when absent.
        """
        if not summary:
            return ""
        m = re.search(r"\(([\d.]+)\s*MB\)", summary)
        if not m:
            return ""
        try:
            mb = float(m.group(1))
        except ValueError:
            return ""
        if mb >= 1024:
            return f"{mb / 1024:.1f} GB"
        return f"{mb:.1f} MB"

    def _bk_show_status(self, msg: str):
        """Show busy/prompt status in the tiles' slot. Hiding the whole tiles
        row (rather than the two labels inside it) is what keeps the card from
        showing two empty captioned frames while an operation runs. The row is
        restored by _refresh_backup_card."""
        self._bk_status.setText(msg)
        self._bk_state_stack.setCurrentWidget(self._bk_status)

    def _bk_set_busy(self, busy: bool, msg: str = ""):
        self._bk_busy = msg if busy else None
        if busy:
            self._bk_backup_btn.setEnabled(False)
            self._bk_restore_btn.setEnabled(False)
            if msg:
                self._bk_show_status(msg)
        else:
            # _refresh_backup_card owns the page choice (tiles when ludusavi is
            # present, status when it isn't), so don't pre-empt it here.
            self._refresh_backup_card()

    # How long a backup/restore result stays on the card before the tile
    # reverts to its normal contents. One named constant so the duration is
    # tunable in one place instead of buried in a QTimer.start() call.
    BK_FLASH_MS = 9000

    def _bk_flash(self, text: str, ok: bool = True, tip: str = ""):
        """Flash the backup-info line green (success) or red (failure) with a
        result summary, replacing it in place for BK_FLASH_MS, then restore the
        real line. Theme-aware."""
        col = _t("#4ade80", "#16a34a") if ok else _t("#f87171", "#dc2626")
        # The flash lands in the manual tile, so the row must be back from
        # whatever _bk_show_status did before the result can be seen.
        self._bk_state_stack.setCurrentWidget(self._bk_tiles_row)
        # Preserve the result while the asynchronous backup count refreshes.
        self._bk_flash_text = text
        self._bk_flash_col  = col
        self._bk_flash_tip  = tip or text
        self._bk_manual_lbl.setText(text)
        self._bk_manual_lbl.setToolTip(tip or text)
        self._bk_manual_lbl.setStyleSheet(self._bk_detail_ss + f"color: {col}; font-weight: 600;")
        self._bk_manual_lbl.show()
        # Restart the revert timer so back-to-back flashes don't fight.
        if getattr(self, "_bk_flash_timer", None) is not None:
            self._bk_flash_timer.stop()
        self._bk_flash_timer = QTimer(self)
        self._bk_flash_timer.setSingleShot(True)
        self._bk_flash_timer.timeout.connect(self._bk_flash_clear)
        self._bk_flash_timer.start(self.BK_FLASH_MS)

    def _bk_flash_clear(self):
        # Stop the timer FIRST. The refresh below re-asserts the flash while the
        # timer is active, so an explicit clear (rather than the timeout, where
        # a single-shot timer is already inactive) would otherwise restore the
        # very message it was called to remove.
        if getattr(self, "_bk_flash_timer", None) is not None:
            self._bk_flash_timer.stop()
        # Drop the inline color (back to the #fieldHint QSS rule) and let the
        # normal refresh restore the real backup-info line.
        self._bk_manual_lbl.setStyleSheet(self._bk_detail_ss)
        self._bk_manual_lbl.setToolTip("")
        self._refresh_backup_card()

    # -- Backup flow ----------------------------------------------------------
    # Runs find first, unless a cached title triggers the stored-title shortcut
    # (which still self-heals via one preview before trusting the cache).

    def _current_exe_from_ui(self) -> str:
        """Read the exe path directly from the live UI widgets.
        This reflects whatever the user has typed/browsed, even before Save."""
        kind = self.game.get("game_type", "")
        try:
            if kind == "gog":
                if getattr(self, "_gog_mode", "import") == "browse":
                    return getattr(self, "gog_exe_input", None) and self.gog_exe_input.text().strip() or ""
                else:
                    data = getattr(self, "gog_combo", None) and self.gog_combo.currentData()
                    return (data or {}).get("exe_path", "") if data else ""
            elif kind in ("proton", "native"):
                return self._active_exe_input().text().strip()
        except Exception:
            pass
        return ""

    def _on_backup_now(self):
        live_exe = self._current_exe_from_ui()
        if live_exe:
            self.game = dict(self.game, exe_path=live_exe)
        if not self._bk_lud_mode():
            self._trigger_manual_backup()
            return
        if not find_ludusavi():
            NAGOMessageBox.warning(self, "Ludusavi Not Installed",
                "Install Ludusavi first from Settings -> Ludusavi.")
            return
        if not self.game.get("id"):
            return          # no Save backups tab before the game is added
        title, _confirmed = self._bk_match_state()
        if not title:
            # No match yet: pick one from the dropdown, then back up with it.
            self._bk_backup_after_pick = True
            self._bk_match_box.showPopup()
            return
        self._bk_set_busy(True, "Backing up…")

        def _done(r: dict, gid=self.game["id"]):
            _record_backup(gid, r, custom=False)
            if not sip.isdeleted(self):
                self._bk_backup_done(r)
        run_job(_engine.backup, dict(self.game), title, "manual",
                on_done=_done, on_failed=self._on_backup_failed)

    def _bk_backup_done(self, r: dict):
        self._bk_forget_versions()
        _SAVE_LIST_CACHE.pop(self.game.get("id"), None)
        self._bk_list_key = None
        self._bk_set_busy(False)
        if r.get("anyFailed") or not r.get("fileCount"):
            self._bk_flash("Backup incomplete. Some files failed." if r.get("anyFailed") else
                           "Nothing backed up: the match found no save files", ok=False)
            return
        mb = r.get("totalBytes", 0) / (1024 * 1024)
        self._bk_flash("Already backed up" if r.get("unchanged") else
                       f"Backed up — {r['fileCount']} file(s) ({mb:.1f} MB)", ok=True)

    # ── Manual raw-copy backup ────────────────────────────────────────────────

    def _load_custom_paths(self) -> list:
        """Read stored custom_save_paths from DB. Returns [] on missing/empty."""
        raw = (self.game.get("custom_save_paths") or "").strip()
        if not raw:
            gid = self.game.get("id")
            if gid:
                try:
                    row = editor_data.custom_paths(gid)
                    if row:
                        raw = (row[0] or "").strip()
                except Exception:
                    pass
        if not raw:
            return []
        try:
            data = json.loads(raw)
            return [str(p) for p in data if str(p).strip()] if isinstance(data, list) else []
        except Exception:
            return []

    def _save_custom_paths(self, paths: list) -> bool:
        payload = json.dumps(paths, ensure_ascii=False)
        gid = self.game.get("id")
        if gid:
            try:
                editor_data.update_backup(gid, custom_save_paths=payload)
            except sqlite3.Error as exc:
                _NAGOLog.session(f"[manual-backup] save paths for game {gid} failed: {exc}")
                NAGOMessageBox.warning(self, "Save Paths", "Could not store these paths. Please retry.")
                return False
        self.game = dict(self.game, custom_save_paths=payload)
        return True

    def _trigger_manual_backup(self):
        """Entry point for manual raw-copy fallback.
        Uses stored paths if present; opens ManualPathsDialog if not."""
        paths = self._load_custom_paths()
        if paths:
            # Paths already known — back up silently without asking.
            self._run_manual_backup(paths)
        else:
            # No paths stored yet — open picker.
            self._open_manual_paths_dialog(after_accept="backup")

    def _open_manual_paths_dialog(self, after_accept: str = "backup"):
        """Open ManualPathsDialog. On accept, store paths then optionally backup."""
        dlg = ManualPathsDialog(
            self.game, self._load_custom_paths(), parent=self,
            ok_label="Save" if after_accept == "edit" else "Back up now",
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            self._refresh_backup_card()
            return
        paths = dlg.result_paths()
        # Always persist the accepted state — including an empty list. Clearing
        # the list is a deliberate edit and MUST overwrite the stored paths,
        # otherwise the next backup reads the stale previous list from the DB.
        if not self._save_custom_paths(paths):
            return
        if not paths:
            # Nothing selected — can't back up. Refresh; the next manual backup
            # reopens this picker since no paths are stored.
            self._refresh_backup_card()
            return
        if after_accept == "backup":
            self._run_manual_backup(paths)
        else:
            self._refresh_backup_card()

    def _run_manual_backup(self, paths: list):
        """Start ManualBackupWorker with the given paths."""
        self._bk_set_busy(True, "Backing up (manual)...")
        self._manual_worker = ManualBackupWorker(self.game, paths)
        self._manual_worker.done.connect(
            lambda r, gid=self.game.get("id"): _record_backup(gid, r, custom=True))
        self._manual_worker.done.connect(self._on_manual_backup_done)
        self._manual_worker.failed.connect(self._on_manual_backup_failed)
        self._manual_worker.finished.connect(self._manual_worker.deleteLater)
        self._manual_worker.start_or_fail(self._on_manual_backup_failed)

    def _on_manual_backup_done(self, result: dict):
        fc   = result.get("fileCount", 0)
        mb   = result.get("totalBytes", 0) / (1024 * 1024)
        _NAGOLog.session(
            f"[manual-backup] done  game='{self.game.get('name','')}'"
            f"  files={fc}  size={mb:.2f} MB  dest='{result.get('dest','')}'"
        )
        self._bk_set_busy(False)
        skipped = [f"{self._save_place(path)}: {why}" for path, why in result.get("skipped") or ()]
        if not fc:
            self._bk_flash("Nothing backed up", ok=False)
            NAGOMessageBox.warning(self, "Nothing Backed Up",
                                   "No save files were found.\n\n" + _some_of(skipped, "\n"))
            return
        text = "Already backed up" if result.get("unchanged") else "Backed up"
        if skipped:
            text += f", {len(skipped)} skipped"
        elif not result.get("unchanged"):
            text += f" — {fc} file(s) ({mb:.1f} MB)"
        self._bk_flash(text, ok=True, tip="Skipped:\n" + _some_of(skipped, "\n") if skipped else "")

    def _on_manual_backup_failed(self, msg: str):
        _NAGOLog.session(
            f"[manual-backup] failed  game='{self.game.get('name','')}'"
            f"  reason={msg}"
        )
        self._bk_set_busy(False)
        self._bk_flash("Backup failed", ok=False)
        NAGOMessageBox.warning(self, "Manual Backup Failed", msg)

    def _on_edit_manual_paths(self):
        """Open ManualPathsDialog to let the user update stored paths."""
        self._open_manual_paths_dialog(after_accept="edit")

    # ── Manual restore (raw-copy reverse) ─────────────────────────────────────

    def _raw_versions(self) -> list:
        """The Custom paths backups; none when the folder can't be read."""
        try:
            return raw_versions(self.game)
        except (OSError, ValueError):
            return []

    def _restore_manual(self):
        """Show the Custom paths backups and restore the one picked."""
        dlg = RawBackupPicker(self, self.game, self._raw_versions())
        ok = dlg.exec() == QDialog.DialogCode.Accepted
        if dlg.deleted_any:
            self._refresh_backup_card()
        if not ok:
            return
        root, version, _title = dlg.chosen()
        src_root = Path(root) / version
        paths = self._load_custom_paths()
        if not paths:
            NAGOMessageBox.warning(self, "No Saved Paths",
                "No save paths are set for this game. Add them under Save paths first.")
            return
        title = (self.game.get("name") or "").strip()
        try:
            paths = [str(Path(p).expanduser()) for p in paths]
            approved = raw_approval(src_root, paths)
        except (ValueError, OSError, _engine.EngineError) as exc:
            NAGOMessageBox.warning(self, "Restore Failed", str(exc))
            return
        if src_root.parent == NAGO_MANUAL_BACKUPS:
            if NAGOMessageBox.question(
                    self, "Legacy Backup",
                    f"This backup is identified by title only and may belong to another game.\n"
                    f"{src_root}\n\nUse this backup?") != QMessageBox.StandardButton.Yes:
                return

        self._bk_set_busy(True, "Checking…")
        run_job(raw_plan, src_root, paths, on_failed=self._on_manual_restore_failed,
                on_done=lambda plan: self._restore_checked(src_root, paths, approved, title, plan))

    def _save_place(self, path) -> str:
        """A save path as the list on this tab shows it."""
        exe = (self.game.get("exe_path") or "").strip()
        install = (self.game.get("install_dir") or "").strip() or (_find_install_dir(exe) if exe else "")
        return _save_path_display(str(path), install)

    def _restore_checked(self, src_root, paths, approved, title, plan: dict):
        """Say where each item goes, with dates so the user can see which copy
        is newer, then restore. Nothing is asked when nothing gets replaced."""
        import datetime as _dt
        self._bk_set_busy(False)
        _where = self._save_place
        notes = ""
        if plan["extra"]:
            notes += ("\n\nNot in this backup, so left alone:\n"
                      + _some_of([p.name for p in plan["extra"]], ", "))
        if plan["skipped"]:
            notes += ("\n\nNot restored, no longer in Save paths:\n"
                      + _some_of([_where(p) for p in plan["skipped"]], "\n"))
        if plan["same"]:
            self._bk_flash("Saves already match", ok=True)
            if notes:
                NAGOMessageBox("info", "Saves Already Match",
                               "Nothing to restore." + notes, self).exec()
            return

        def _fmt(ts: float) -> str:
            return _dt.datetime.fromtimestamp(ts).strftime("%d-%m-%Y %H:%M") if ts > 0 else "none"

        lines = []
        for place in plan["places"]:
            bk_ts, live_ts = place["backup"], place["live"]
            age = ("" if live_ts <= 0 else "   (backup is newer)" if bk_ts > live_ts else
                   "   (current is newer)" if live_ts > bk_ts else "   (same age)")
            lines.append(f"• {_where(place['path'])}\n"
                         + (f"     made from: {_where(place['was'])}\n" if place["was"] else "")
                         + f"     backup:  {_fmt(bk_ts)}\n"
                         f"     current: {_fmt(live_ts)}{age}")
        replaces = any(place["live"] > 0 for place in plan["places"])
        if replaces or plan["skipped"] or any(place["was"] for place in plan["places"]):
            body = f"Restore \"{title}\" to:\n\n" + _some_of(lines, "\n") + notes
            if any(place["was"] for place in plan["places"]):
                body += "\n\nThis backup was made from another folder. Check it's the right one."
            if replaces:
                body += "\n\nYour current saves are backed up first."
            if NAGOMessageBox.question(self, "Restore Saves", body) \
                    != QMessageBox.StandardButton.Yes:
                return

        if self._restore_blocked_by_running():
            return
        self._bk_set_busy(True, "Restoring (manual)...")
        self._manual_restore_worker = ManualRestoreWorker(self.game, paths, approved, src_root)
        self._manual_restore_worker.done.connect(self._on_manual_restore_done)
        self._manual_restore_worker.failed.connect(self._on_manual_restore_failed)
        self._manual_restore_worker.finished.connect(
            self._manual_restore_worker.deleteLater
        )
        self._manual_restore_worker.start_or_fail(self._on_manual_restore_failed)

    def _on_manual_restore_done(self, result: dict):
        if self.game.get("prefix_path"):
            self.prefix_modified.emit(self.game["prefix_path"])
        _SAVE_LIST_CACHE.pop(self.game.get("id"), None)
        self._bk_list_key = None
        n = result.get("restored", 0)
        _NAGOLog.session(
            f"[manual-restore] done  game='{self.game.get('name','')}'  files={n}"
        )
        self._bk_set_busy(False)
        self._bk_flash(f"Restored {n} file(s)", ok=True)

    def _on_manual_restore_failed(self, msg: str):
        _NAGOLog.session(
            f"[manual-restore] failed  game='{self.game.get('name','')}'  reason={msg}"
        )
        self._bk_set_busy(False)
        self._bk_flash("Restore failed", ok=False)
        NAGOMessageBox.warning(self, "Restore Failed", msg)

    def _on_backup_failed(self, msg: str):
        _NAGOLog.session(
            f"[ludusavi][backup] failed for '{self.game.get('name', '')}'  reason: {msg}"
        )
        self._bk_set_busy(False)
        self._bk_flash("Backup failed", ok=False)
        NAGOMessageBox.warning(self, "Backup Failed", msg)

    # -- Restore flow ---------------------------------------------------------
    # Also runs find first -- same reasoning as backup.

    def _on_restore(self):
        live_exe = self._current_exe_from_ui()
        if live_exe:
            self.game = dict(self.game, exe_path=live_exe)
        title, _c = self._bk_match_state()
        raw_ok = bool(self._raw_versions())
        if raw_ok and (not self._bk_lud_mode() or not title or not find_ludusavi()):
            self._restore_manual()
            return
        if not find_ludusavi():
            NAGOMessageBox.warning(self, "Ludusavi Not Installed",
                "Install Ludusavi first from Settings -> Ludusavi.")
            return
        if not self.game.get("id"):
            return
        self._bk_set_busy(True)
        game = dict(self.game)

        def _listed(vs):
            self._bk_vers, self._bk_vers_title = list(vs), title
            if not vs:
                self._bk_set_busy(False)
                if raw_ok:
                    self._restore_manual()
                    return
                NAGOMessageBox.warning(self, "No Backup Found",
                    "No backups were found on disk for this game.")
                return
            self._bk_show_versions(title, vs, -1)
        run_job(_engine.versions_for_restore, game, title, on_done=_listed,
                on_failed=lambda m: (self._bk_set_busy(False),
                                     NAGOMessageBox.warning(self, "Couldn't List Backups", m)))

    def _bk_show_versions(self, title: str, vs: list, overwrite: int):
        labels = {}
        for v in vs:
            base = _KIND_LABELS[v["kind"]]
            if v.get("recovery"):
                base += f" · previous #{v['recovery']}"
            labels[v["root"]] = f"{base} (old)" if v["legacy"] else base
        dlg = RestoreVersionPickerDialog(self, self.game.get("name", ""), title, vs,
                                         overwrite_count=overwrite, root_labels=labels,
                                         game=self.game)
        ok = dlg.exec() == QDialog.DialogCode.Accepted
        if dlg.deleted_any:
            self._bk_forget_versions()
        if not ok:
            self._bk_set_busy(False)
            return
        root, name, match = dlg.chosen()
        v = next((x for x in vs if x["root"] == root and x["name"] == name
                  and (x.get("title") or title) == match), None)
        if v is None or self._restore_blocked_by_running():
            self._bk_set_busy(False)
            return
        self._bk_set_busy(True, "Restoring…")
        game = dict(self.game)

        def reviewed(plan):
            if not plan["files"]:
                self._on_restore_failed("That backup contains no save files.")
                return
            if plan["overwrite"]:
                prompt = f"This version can replace {plan['overwrite']} existing save files. Restore it?"
                prompt += "\n\nYour current saves are backed up first."
                if v.get("recovery"):
                    prompt += f"\n\nDestination: {plan['destination']}"
                if NAGOMessageBox.question(self, "Restore Saves", prompt) != QMessageBox.StandardButton.Yes:
                    self._bk_set_busy(False)
                    return
            if self._restore_blocked_by_running():
                self._bk_set_busy(False)
                return
            run_job(_engine.restore, game, title, v, approved=plan,
                    on_done=self._bk_restore_done, on_failed=self._on_restore_failed)

        run_job(_engine.restore_plan, game, title, v, on_done=reviewed,
                on_failed=self._on_restore_failed)

    def _bk_restore_done(self, r: dict):
        if self.game.get("prefix_path"):
            self.prefix_modified.emit(self.game["prefix_path"])
        _SAVE_LIST_CACHE.pop(self.game.get("id"), None)
        self._bk_list_key = None
        self._bk_set_busy(False)
        n = r.get("fileCount", 0)
        mb = r.get("totalBytes", 0) / (1024 * 1024)
        if not n:
            self._bk_flash("Nothing restored — no backup data found", ok=False)
        elif r.get("anyFailed"):
            self._bk_flash(f"Restored {n} file(s), some failed", ok=False)
        else:
            self._bk_flash(f"Restored {n} file(s) ({mb:.1f} MB)", ok=True)

    def _on_restore_failed(self, msg: str):
        _NAGOLog.session(
            f"[ludusavi][restore] failed for '{self.game.get('name', '')}'  reason: {msg}"
        )
        self._bk_set_busy(False)
        self._bk_flash("Restore failed", ok=False)
        NAGOMessageBox.warning(self, "Restore Failed", msg)
