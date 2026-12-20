"""Library and Tools views, card presentation and entry management."""

from contextlib import closing
import sqlite3
import json
import subprocess
import threading
from pathlib import Path

from PyQt6.QtCore import pyqtSignal, QEvent, Qt, QTimer
from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import (
    QApplication, QComboBox, QDialog, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from . import library_model, theme
from .config import browse_dir, clean_sgdb_key, get_setting, remember_browse_dir
from .common import _pil_image, _util, _utils, ART_PATH
from .logs import _NAGOLog
from .db import (
    db_category_positions, db_get_game, db_update_game, _save_icon_bytes, db_con,
    db_get_categories, db_get_game_categories, db_set_game_categories,
)
from .theme import _set_card_style_flags
from .icons import ph_icon
from .widgets_base import _NAGODialog, NAGOCheckBox, NAGOMessageBox, NAGOSmoothScroller
from .prefix import (
    PrefixLookupError, _trash_or_delete_path,
    prefix_in_use_reason, prepare_prefix_for_run, resolve_prefix, slugify,
)
from .prefix_recovery import tool_prefix
from .optiscaler import optiscaler_forget_game
from .tools import SteamPlaytimeWorker
from . import backup_engine as _engine
from .backup_ui import run_job
from .saves_ui import ManualBackupWorker
from .runners import LaunchAbort, configured_proton, windows_runner
from .processes import (
    _count_wineprefix_processes, _kill_wineserver_for_prefix_async,
    _nago_entries_running_in_prefix, _prefix_run_exit_status,
    _prefix_run_log_footer, _prefix_run_log_header,
)
from .wine_reg import _prefix_run_scale, _restore_tool_dpi
from .run_in_prefix import _RunInPrefixWorker
from .library_grid import _LibraryGrid
from .removal import (
    _install_delete_target, _move_to_trash, _identity, prefix_delete_plan, _rmtree_checked,
    _safe_prefix_folder,
    remove_row, _wipe_entry_data, _wipe_paths, history_add, RemoveEntryDialog,
)
from .art_workers import _thumb_cache_path, SGDBWorker, ThumbnailWorker
from .cards import GameCard
from .game_dialog import GameDialog
from .art_dialogs import _art_src_of, _set_art_src, ArtPickerDialog
from .lifecycle import LaunchController
from .launch_env import prefix_tool_env


# ── Library Page ───────────────────────────────────────────────────────────────
class LibraryPage(QWidget):
    status_message = pyqtSignal(str)
    status_warning = pyqtSignal(str)   # same bar, in amber: something to fix
    launch_notes_changed = pyqtSignal()   # the Game log's head gained lines
    game_launched  = pyqtSignal(str)   # emitted after a game process starts, carries log path
    game_exited    = pyqtSignal(int)   # a Popen-tracked game/tool process ended (its id)
    running_changed = pyqtSignal()     # the set from running_ids() changed (sidebar dots)
    prefixes_changed = pyqtSignal()
    # (name, job): folders the Trash refused after Remove; asks about a
    # permanent delete on the UI thread (_offer_permanent_delete).
    trash_refused = pyqtSignal(str, object)
    view_count = pyqtSignal(int)      # entries in this view, search ignored (-1 = loading)
    history_changed  = pyqtSignal()    # a game moved to History from here

    converted      = pyqtSignal()      # emitted when an entry flips is_tool (Library<->Tools)

    def __init__(self, config: dict, parent=None, is_tool: int = 0):
        super().__init__(parent)
        self.config = config
        self.trash_refused.connect(self._offer_permanent_delete)
        _set_card_style_flags(config)
        # is_tool=0 → Library grid (games); is_tool=1 → Tools grid (Windows
        # launchers/mod managers, game_type='proton' + is_tool=1). Same class,
        # same launch/poll/playtime/cover/backup pipeline; only the master query
        # is scoped by this flag. The Tools instance is never wired to the
        # category sidebar, so it always sees category_id=None (flat grid).
        self._is_tool: int = 1 if is_tool else 0
        self._all_games: list[dict] = []   # master list — full DB, never filtered
        self._game_cats: dict[int, set] = {}  # game_id -> set of category_ids
        self._games: list[dict] = []       # current visible ordered subset
        self._cards = {}
        self._current_filter_text: str = ""
        self._current_category_id = None
        self._show_hidden: bool = False        # toggled by the eye button in toolbar
        self._empty_lbl_e = None
        self._empty_lbl_h = None
        # Thumbnail generation — bumped on every _full_rebuild and echoed back
        # by ThumbnailWorker.loaded. _on_thumb_loaded drops emissions from a
        # superseded worker so stale-size covers can't land on rebuilt cards
        # (e.g. card width changed while covers were still streaming in).
        self._thumb_gen: int = 0
        # Maps game_id -> _RunInPrefixWorker for right-click "Run File in Prefix"
        # runs kicked off from the card menu. Separate from _running_games (the
        # actual game launches) — a tool/installer can run in a game's prefix
        # independently of whether the game itself is running.
        self._prefix_run_workers: dict[int, "_RunInPrefixWorker"] = {}
        self._single_cover_workers: set = set()  # keeps refs alive until threads finish
        self.lifecycle = LaunchController(config, self)
        self.lifecycle.state_changed.connect(self._set_card_running)
        self.lifecycle.playtime_changed.connect(self._update_playtime)
        self.lifecycle.backup_changed.connect(self._show_backup_status)
        self.lifecycle.graphics_changed.connect(self._dx_cache_set)
        self.lifecycle.settings_requested.connect(self._open_settings)
        self.lifecycle.status_message.connect(self.status_message)
        self.lifecycle.status_warning.connect(self.status_warning)
        self.lifecycle.launch_notes_changed.connect(self.launch_notes_changed)
        self.lifecycle.game_launched.connect(self.game_launched)
        self.lifecycle.game_exited.connect(self.game_exited)
        self.lifecycle.running_changed.connect(self.running_changed)
        self._build()
        # MainWindow loads cards after the first frame. A zero-delay timer can run before
        # the compositor shows it. Fall back if the frame signal never arrives.
        QTimer.singleShot(1500, self._initial_reload)

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.scroll = QScrollArea()
        self.scroll.setObjectName("libraryScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.container = _LibraryGrid()
        self.container.setObjectName("libraryGrid")
        self.container.set_accent(get_setting("accent_color", self.config))
        self.container.reorder_requested.connect(self._reorder_games)
        self.scroll.setObjectName("libraryScroll")
        self.scroll.viewport().setObjectName("libraryViewport")
        self.scroll.setWidget(self.container)
        # Smooth mouse-wheel scrolling for the grid. Touchpads pass through
        # untouched; blocked (native instant) during a card drag.
        self._smooth = NAGOSmoothScroller(
            self.scroll,
            blocked=lambda: self.container._drag_src_card is not None,
            on_glide_changed=self.container._set_gliding)
        self._smooth.enabled = bool(get_setting("smooth_scroll", self.config))
        self.container._glide_cancel = self._smooth.cancel
        # Auto-hide: the handle is transparent while idle (QSS sbIdle rule)
        # and snaps back on any scroll, hover or drag. No fade on purpose —
        # an animated fade would need a custom-painted scrollbar.
        _bar = self.scroll.verticalScrollBar()
        _bar.setProperty("sbIdle", True)
        self._sb_timer = QTimer(self)
        self._sb_timer.setSingleShot(True)
        self._sb_timer.setInterval(1200)
        self._sb_timer.timeout.connect(lambda: self._sb_set_idle(True))
        _bar.valueChanged.connect(lambda _v: self._sb_wake())
        _bar.installEventFilter(self)
        layout.addWidget(self.scroll)

    def _sb_wake(self):
        self._sb_set_idle(False)
        self._sb_timer.start()

    def _sb_set_idle(self, idle: bool):
        bar = self.scroll.verticalScrollBar()
        if idle and (bar.isSliderDown() or bar.underMouse()):
            self._sb_timer.start()      # still in use — check again later
            return
        if bool(bar.property("sbIdle")) == idle:
            return
        bar.setProperty("sbIdle", idle)
        bar.style().unpolish(bar)
        bar.style().polish(bar)
        bar.update()

    def eventFilter(self, obj, ev):
        if obj is self.scroll.verticalScrollBar():
            t = ev.type()
            if t == QEvent.Type.Enter:
                self._sb_timer.stop()
                self._sb_set_idle(False)
            elif t in (QEvent.Type.Leave, QEvent.Type.MouseButtonRelease):
                self._sb_timer.start()
        return super().eventFilter(obj, ev)

    def update_config(self, cfg: dict):
        self.config = cfg
        self.lifecycle.config = cfg
        _set_card_style_flags(cfg)

    def _flow_width(self) -> int:
        """Width the card flow should use. Always reserves the vertical
        scrollbar gutter — whether or not the scrollbar is currently shown —
        so the column count can't oscillate when content height sits right at
        the viewport threshold (scrollbar toggling changed viewport width,
        which re-triggered reflow, which toggled the scrollbar: flicker loop).
        The scrollbar itself stays ScrollBarAsNeeded; only the flow math
        pretends it is always there."""
        sb_w = self.scroll.verticalScrollBar().sizeHint().width()
        fw   = self.scroll.frameWidth() * 2
        return max(0, self.scroll.width() - fw - sb_w)

    def _reflow(self):
        """Re-position all visible cards using the container's flow layout."""
        ordered = [self._cards[g["id"]] for g in self._games if g["id"] in self._cards]
        self.container.reflow(ordered, self._flow_width())
        self._recenter_empty_labels()

    def _recenter_empty_labels(self):
        """Width/centering for the absolutely-positioned empty-state labels.
        Two traps fixed here, both burned once already:
        (1) isHidden(), NOT isVisible() — the labels are typically created
            during startup reload while this page is hidden, where
            isVisible() is False for every child regardless of setVisible;
            isHidden() reflects only the explicit flag we set.
        (2) The viewport width is stale until the page has been current for
            a full layout pass; the scroll area's own width is correct even
            on a hidden page (the stack pre-sizes it) — same source the
            card flow uses, which is why cards never had this bug."""
        if self._empty_lbl_e is None or self._empty_lbl_e.isHidden():
            return
        vw = self.scroll.viewport().width()
        if vw <= 1:
            vw = self._flow_width()
        if vw > 0:
            self._empty_lbl_e.setFixedWidth(vw)
            self._empty_lbl_h.setFixedWidth(vw)
        # THE actual first-visit bug (found via on-hardware [empty-dbg] logs,
        # after two wrong width/visibility theories): a zero-card
        # container.reflow() shrinks the container to its ~48px empty
        # minimum, clipping labels positioned at y=80/120 out of existence.
        # Which callback lands last (filter's setFixedHeight(200) vs a late
        # reflow) was a coin flip — first visits lost it, later ones won.
        # Re-asserting the empty-state height here makes the helper the last
        # word regardless of ordering, since every path ends by calling it.
        if self.container.height() < 200:
            self.container.setFixedHeight(200)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Same-frame reflow: cards track the window edge instead of landing a
        # frame late (visible swim/stutter during interactive resize).
        self._reflow()
        # Settle pass after the scroll area finalizes its own layout this tick;
        # if geometry didn't change, the moves are no-ops.
        QTimer.singleShot(0, self._reflow)

    def _initial_reload(self):
        """First load of this page (once). Steam playtime sync follows it —
        it updates loaded entries, so before the first load it found none."""
        if getattr(self, "_initial_done", False):
            return
        self._initial_done = True
        self.reload()
        # Sync Steam playtime once at startup in a background thread.
        # No key = no-op. On success, _apply_steam_playtime() writes DB and
        # updates any already-rendered cards in-place via update_playtime().
        QTimer.singleShot(500, self._startup_steam_sync)

    def reload(self, filter_text: str = None, category_id: int = None):
        """Full rebuild — destroys and recreates all cards from DB.

        Only three callers: startup, a Library<->Tools conversion
        (_edit_game when is_tool flips), and a card-width change
        (_on_config_saved). Add / edit / delete / hide / category-assign are
        all INCREMENTAL — they mutate _all_games / _game_cats / _cards
        directly and end with _apply_filter(). Do NOT add callers here for
        those paths; a full rebuild re-composes every cover and flashes the
        whole grid.

        For view switches and search use _apply_filter().
        When called with no args, preserves the current filter/category state."""
        # Preserve existing view state if no explicit args given
        if filter_text is None:
            filter_text = self._current_filter_text
        if category_id is None:
            category_id = self._current_category_id

        self.container.setUpdatesEnabled(False)
        try:
            self._full_rebuild()
            self._apply_filter(filter_text, category_id, _reflow=True)
        finally:
            self.container.setUpdatesEnabled(True)

    def _full_rebuild(self):
        """Load all games from DB, create all cards, load all covers.
        Does NOT show/hide — call _apply_filter() after."""
        # Tear down existing cards — hide and reparent to None so Qt destroys them
        for card in list(self._cards.values()):
            card.hide()
            card.setParent(None)
            card.deleteLater()
        self._cards.clear()
        # Null out empty-state label refs — their C++ objects are now deleted
        if self._empty_lbl_e is not None:
            self._empty_lbl_e.setParent(None)
            self._empty_lbl_e.deleteLater()
            self._empty_lbl_e = None
        if self._empty_lbl_h is not None:
            self._empty_lbl_h.setParent(None)
            self._empty_lbl_h.deleteLater()
            self._empty_lbl_h = None

        # Load all games (no filter — master list)
        con = db_con()
        try:
            cur = con.execute("SELECT * FROM games WHERE is_tool=? ORDER BY sort_pos, name COLLATE NOCASE",
                              (self._is_tool,))
            cols_desc = [d[0] for d in cur.description]
            self._all_games = [dict(zip(cols_desc, row)) for row in cur.fetchall()]

            # Bulk-load category memberships in one query
            cat_rows = con.execute(
                "SELECT game_id, category_id FROM game_categories"
            ).fetchall()
        finally:
            con.close()
        self._game_cats = {}
        for gid, cid in cat_rows:
            self._game_cats.setdefault(gid, set()).add(cid)

        self._populate_cards()

    def _populate_cards(self):
        # Create a card for every game — all hidden until _apply_filter positions them
        running = self.running_ids()
        for game in self._all_games:
            card = self._make_card(game)
            card.setVisible(False)
            self._cards[game["id"]] = card
            if game["id"] in running:
                card.set_running(True)
            elif self.lifecycle.preparing(game["id"]):
                card.set_running(False, launching=True)

        # Kick off cover loading for all games — the worker composes finished
        # covers off-thread (scale + corners + scrim). Sizes/DPR are captured
        # here, AFTER _apply_card_width has updated the globals, so a rebuild
        # triggered by a card-width change always composes at the new size.
        self._thumb_gen += 1
        screen = self.screen() or QApplication.primaryScreen()
        dpr    = screen.devicePixelRatio() if screen else 1.0
        # Covers already in THUMB_CACHE go on the cards right here, so they
        # appear together with the cards (a small PNG each, ~1-2 ms) instead
        # of streaming in one by one from the worker after a full-size decode.
        # Only covers that are new or changed go to the worker, which also
        # stores them for next time.
        tasks = []
        self._thumb_keys = set()
        _set_card_style_flags(self.config)
        # Hover details: compose covers without the name-fade (the card adds
        # it while hovered). Kept per page for the single-cover refresh too.
        self._thumb_scrim = not theme._CARD_HOVER_DETAILS
        for g in self._all_games:
            _cov = g.get("cover_path")
            if not _cov:
                continue
            _cp = _thumb_cache_path(_cov, theme.CARD_W, theme.COVER_H, theme.COVER_RADIUS, dpr,
                                    self._thumb_scrim)
            if _cp is None:          # cover file missing
                continue
            self._thumb_keys.add(_cp.name)
            _img = QImage(str(_cp)) if _cp.exists() else QImage()
            card = self._cards.get(g["id"])
            if not _img.isNull() and card is not None:
                _img.setDevicePixelRatio(dpr)
                card.apply_composed_cover(_img, self._thumb_scrim)
            else:
                tasks.append((g["id"], _cov))
        if tasks:
            self._tw = ThumbnailWorker(tasks, theme.CARD_W, theme.COVER_H,
                                       theme.COVER_RADIUS, dpr, self._thumb_gen,
                                       scrim=self._thumb_scrim)
            self._tw.loaded.connect(self._on_thumb_loaded)
            self._tw.finished.connect(self._tw.deleteLater)
            self._tw.start()

    def _apply_filter(self, filter_text: str = "", category_id: int = None,
                      _reflow: bool = True):
        """Apply the current view and search without recreating cards."""
        self._current_category_id = category_id
        self._current_filter_text = filter_text
        positions = None
        if category_id is not None:
            with closing(db_con()) as con:
                positions = db_category_positions(con, category_id)
        visible, total = library_model.filter_games(
            self._all_games, filter_text, hidden=self._show_hidden, positions=positions)
        self._games = visible
        self.last_count = -1 if (not visible and not getattr(self, "_initial_done", False)) else total
        self.view_count.emit(self.last_count)

        self.container.setUpdatesEnabled(False)
        try:
            # Hide all cards first
            for card in self._cards.values():
                card.setVisible(False)

            if not visible and not getattr(self, "_initial_done", False):
                # Not loaded yet — the cards arrive right after the window's
                # first frame (_initial_reload). Empty here means "loading",
                # and showing "No games yet" for that moment was a lie.
                self.container._ordered = []
            elif not visible:
                # Empty state labels — positioned absolutely in the container.
                # Worded per grid: this class serves both the Library (games)
                # and the Tools page, and "No games yet" on an empty Tools
                # grid reads wrong.
                _noun = "tools" if self._is_tool else "games"
                if filter_text:
                    empty_msg = "No matches found"
                    hint_msg = "Clear the search or try another name"
                elif self._show_hidden:
                    empty_msg = f"No hidden {_noun}"
                    hint_msg  = f"Hide {_noun} via right-click → Hide"
                elif self._is_tool:
                    empty_msg = f"No {_utils} yet"
                    hint_msg  = "Add one with the + button above"
                elif category_id is None:
                    empty_msg = "No games yet"
                    hint_msg  = "Add a game with the + button above"
                else:
                    empty_msg = "No games in this category"
                    hint_msg  = "Right-click any game card → Assign Categories"
                if self._empty_lbl_e is None:
                    self._empty_lbl_e = QLabel(self.container)
                    self._empty_lbl_e.setObjectName("emptyTitle")
                    self._empty_lbl_e.setAlignment(Qt.AlignmentFlag.AlignCenter)
                    self._empty_lbl_h = QLabel(self.container)
                    self._empty_lbl_h.setObjectName("emptyHint")
                    self._empty_lbl_h.setAlignment(Qt.AlignmentFlag.AlignCenter)
                self._empty_lbl_e.setText(empty_msg)
                self._empty_lbl_h.setText(hint_msg)
                self._empty_lbl_e.setVisible(True)
                self._empty_lbl_h.setVisible(True)
                # Centre in the scroll viewport — immediately (best available
                # width) and again next turn: switching to this page and
                # running this filter happen in one event-loop turn, and no
                # resizeEvent is guaranteed to follow (the stack pre-sizes
                # hidden pages, so geometry may not change on switch).
                self._recenter_empty_labels()
                QTimer.singleShot(0, self._recenter_empty_labels)
                self._empty_lbl_e.move(0, 80)
                self._empty_lbl_h.move(0, 120)
                self.container.setFixedHeight(200)
                self.container._ordered = []
            else:
                if self._empty_lbl_e is not None:
                    self._empty_lbl_e.setVisible(False)
                    self._empty_lbl_h.setVisible(False)
                self._reflow()
        finally:
            self.container.setUpdatesEnabled(True)

    def _startup_steam_sync(self):
        """Launch a background Steam playtime fetch. Called once at startup."""
        key = get_setting("steam_api_key", self.config).strip()
        if not key:
            return
        # The Tools page runs this too; neither page asks Steam's API for
        # playtime it has no Steam entries to put it on.
        if not any(g.get("game_type") == "steam" for g in self._all_games):
            return
        self._steam_pt_worker = SteamPlaytimeWorker(key)
        self._steam_pt_worker.done.connect(self._apply_steam_playtime)
        self._steam_pt_worker.finished.connect(self._steam_pt_worker.deleteLater)
        self._steam_pt_worker.start()

    def _apply_steam_playtime(self, bulk: dict):
        """Write fresher Steam playtime to DB and update visible cards in-place.
        Called from SteamPlaytimeWorker.done — always runs on the main thread."""
        if not bulk:
            return
        steam_games = [g for g in self._all_games if g.get("game_type") == "steam"]
        if not steam_games:
            return
        con = db_con()
        try:
            for g in steam_games:
                appid = (g.get("exe_path") or "").strip()
                if not appid:
                    continue
                fresh = bulk.get(appid, 0)
                if fresh > 0 and fresh > (g.get("playtime_minutes") or 0):
                    con.execute(
                        "UPDATE games SET playtime_minutes=? WHERE id=?",
                        (fresh, g["id"])
                    )
                    g["playtime_minutes"] = fresh
                    card = self._cards.get(g["id"])
                    if card:
                        try:
                            card.update_playtime(fresh)
                        except RuntimeError:
                            pass
            con.commit()
        finally:
            con.close()

    def _assign_categories(self, game: dict):
        current = db_get_game_categories(game["id"])
        dlg = CategoryAssignDialog(current, self.parent())
        if dlg.exec() == QDialog.DialogCode.Accepted:
            new_ids = dlg.selected_ids()
            db_set_game_categories(game["id"], new_ids)
            # Keep in-memory category map in sync so _apply_filter is correct
            self._game_cats[game["id"]] = set(new_ids)
            # Re-evaluate visibility. In a category view the game may have just
            # been removed from the category on screen, so its card has to
            # disappear now rather than on the next navigation. Mirrors how
            # _toggle_hide_game and _delete_game end. In the Library root and on
            # the Tools grid (flat, cat is always None) this is a harmless
            # no-op reflow.
            self._apply_filter(self._current_filter_text, self._current_category_id)
            self.status_message.emit(f"Categories updated for {game['name']}")

    def _on_thumb_loaded(self, gid: int, img: QImage, gen: int):
        # Drop emissions from a superseded worker — its covers were composed
        # at a stale card size and would render wrong on the rebuilt cards.
        if gen != self._thumb_gen:
            return
        if gid in self._cards:
            card = self._cards[gid]
            card.apply_composed_cover(img, getattr(self, "_thumb_scrim", True))

    def running_ids(self) -> set:
        return self.lifecycle.running_ids()

    def _open_settings(self, tab):
        window = self.window()
        if hasattr(window, "_show_settings"):
            window._show_settings(tab)

    def _show_backup_status(self, gid, state):
        card = self._cards.get(gid)
        if card:
            try:
                card.show_backup_pill(state)
            except RuntimeError:
                pass

    def _update_playtime(self, gid, minutes):
        card = self._cards.get(gid)
        if card:
            try:
                card.update_playtime(minutes)
            except RuntimeError:
                pass

    def _set_card_running(self, gid: int, on: bool, launching: bool = False) -> None:
        card = self._cards.get(gid)
        if card:
            try:
                card.set_running(on, launching=launching)
            except RuntimeError:
                pass

    def _dx_cache_set(self, gid: int, seen: str, last: str, key: str) -> None:
        """Mirror a stored answer into the in-memory game dicts."""
        for g in self._all_games:
            if g.get("id") == gid:
                g["dx_seen"], g["dx_last"], g["dx_key"] = seen, last, key
        card = self._cards.get(gid)
        if card is not None:
            try:
                card.game["dx_seen"], card.game["dx_last"], card.game["dx_key"] = seen, last, key
            except (RuntimeError, AttributeError, TypeError):
                pass

    def _show_game_log(self, game: dict):
        """Open the most recent log file for a game in the system default editor."""
        log_path = self.lifecycle._game_log_path(game)
        if not log_path.exists():
            self.status_message.emit(f"No log yet for '{game['name']}' — launch it once first")
            return
        try:
            # Cross-DE way to open with the system's default editor for text files
            subprocess.Popen(["xdg-open", str(log_path)])  # output → Terminal tab
            self.status_message.emit(f"Opened log: {log_path.name}")
        except Exception as e:
            self.status_message.emit(f"Couldn't open log: {e}")

    def _edit_game(self, game: dict):
        fresh = self._entry_row(game["id"])
        if not fresh:
            NAGOMessageBox.warning(self, "Edit Game", "Could not read the library entry. Please retry.")
            return
        for key in ("dx_seen", "dx_key", "dx_last", "cover_path", "hero_path",
                    "banner_zoom", "banner_pos", "banner_pos_x", "prefix_owned", "prefix_path"):
            game[key] = fresh[key]
        for k in ("backup_key", "ludusavi_title", "ludusavi_confirmed", "use_ludusavi",
                  "custom_save_paths", "auto_backup", "last_backup", "backup_summary",
                  "backup_location", "last_auto_backup", "auto_backup_summary"):
            if k in fresh:
                game[k] = fresh[k]
        dlg = GameDialog(self.config, game, self.parent())
        if dlg.exec() == QDialog.DialogCode.Accepted:
            d = dlg.result_data
            # Detect a Library<->Tools conversion so we can refresh the grid:
            # a game turned into a tool must disappear from the Library, and a
            # tool turned back into a game must reappear. reload() re-reads with
            # the is_tool=0 filter, so a full rebuild does both.
            _was_tool = bool(game.get("is_tool"))
            _now_tool = bool(d.get("is_tool"))
            # Keep the runner, tool prefix and edited playtime in one transaction.
            try:
                with closing(db_con()) as con, con:
                    db_update_game(con, game["id"], d)
                    if _now_tool:
                        choice = (d.get("_prefix_dropdown_choice") or "").strip()
                        if choice or d.get("_new_tool_prefix"):
                            d["prefix_path"], d["prefix_owned"] = tool_prefix(
                                con, game, d["name"], choice, d.get("_prepared_tool_prefix"))
                            con.execute("UPDATE games SET prefix_path=?, prefix_owned=? WHERE id=?",
                                        (d["prefix_path"], d["prefix_owned"], game["id"]))
                    if "playtime_minutes" in d:
                        con.execute("UPDATE games SET playtime_minutes=? WHERE id=?",
                                    (int(d["playtime_minutes"]), game["id"]))
                    cover_row = con.execute("SELECT cover_path FROM games WHERE id=?",
                                            (game["id"],)).fetchone()
            except (sqlite3.Error, OSError, ValueError) as exc:
                _NAGOLog.session(f"[error] edit game {game['id']} failed: {exc}")
                NAGOMessageBox.warning(self, "Edit Game", "Could not save game settings. Please retry.")
                return
            if "prefix_path" in d and d["prefix_path"] != game.get("prefix_path"):
                self.prefixes_changed.emit()
            # Update the card in-place — no full rebuild, no flash.
            card = self._cards.get(game["id"])
            if card:
                card.update_game_data(d)
                if "playtime_minutes" in d:
                    card.update_playtime(int(d["playtime_minutes"]))
            # Refresh cover if it changed — re-read from DB to get the committed path
            new_cover = cover_row[0] if cover_row else ""
            if new_cover and Path(new_cover).exists():
                self._refresh_single_cover(game["id"], new_cover)
            elif card and not new_cover:
                card._set_placeholder()
            # Keep master game list in sync for DnD / sort order
            for g in self._all_games:
                if g["id"] == game["id"]:
                    g.update(d)
                    g["cover_path"] = new_cover
                    break
            # Library<->Tools conversion: full rebuild so the card appears in or
            # disappears from the Library grid to match its new is_tool state.
            if _was_tool != _now_tool:
                self.reload()
                # Rebuild the sibling grid too — the entry must appear on the
                # page it just moved to, not only vanish from this one.
                self.converted.emit()

    def _make_card(self, game: dict) -> "GameCard":
        """A card wired to this page. The one place cards are built, so a new
        card action can't be connected in one spot and forgotten in another."""
        card = GameCard(game, accent_color=get_setting("accent_color", self.config),
                        parent=self.container)
        card.launch_requested.connect(self.lifecycle.launch)
        card.edit_requested.connect(self._edit_game)
        card.delete_requested.connect(self._delete_game)
        card.history_requested.connect(self._move_to_history)
        card.cover_requested.connect(self.pick_cover)
        card.categories_requested.connect(self._assign_categories)
        card.show_log_requested.connect(self._show_game_log)
        card.delete_prefix_requested.connect(self._delete_prefix)
        card.force_terminate_requested.connect(self.lifecycle.terminate)
        card.kill_prefix_procs_requested.connect(self._kill_prefix_processes)
        card.run_in_prefix_requested.connect(self._run_file_in_prefix)
        card.stop_prefix_run_requested.connect(self._stop_prefix_run)
        card.hide_requested.connect(self._toggle_hide_game)
        return card

    def _entry_row(self, gid: int) -> "dict | None":
        try:
            return db_get_game(gid)
        except Exception as e:
            _NAGOLog.session(f"[warn] _entry_row({gid}): {e}")
            return None

    def _refuse_if_running(self, gid: int, verb: str) -> bool:
        if self.lifecycle.busy(gid):
            _noun = _util if self._is_tool else "game"
            NAGOMessageBox.warning(
                self, "Still Running",
                f"This {_noun} is still running. Close it first (or use Force "
                f"Terminate), then {verb} it.")
            return True
        return False

    def _drop_entry(self, game: dict) -> None:
        """Forget an entry: its NAGO data (_wipe_entry_data) and everything
        this page tracked for it, card included. On-disk leftovers are the
        caller's business."""
        gid = game["id"]
        _wipe_entry_data(game)
        optiscaler_forget_game(gid)
        self.lifecycle.forget(gid)
        self._all_games = [g for g in self._all_games if g["id"] != gid]
        self._game_cats.pop(gid, None)
        card = self._cards.pop(gid, None)
        if card:
            card.hide()
            card.setParent(None)
            card.deleteLater()
        self._apply_filter(self._current_filter_text, self._current_category_id)
        self.prefixes_changed.emit()

    def _wipe_in_background(self, name, heavy, install, install_trash, game, identities):
        # Only this live job has proof of the approved directories. Never retry
        # a bare path after restart, when it may belong to another entry.
        def _work():
            notes = []
            refused_install = None
            # The install folder may itself be inside the prefix.
            if install is not None:
                tgt, why = _install_delete_target(game)
                if (tgt != install or not identities.get(str(install))
                        or _identity(install) != identities[str(install)]):
                    notes.append(f"game folder kept ({why or 'changed since'})")
                    _NAGOLog.session(f"[remove] game folder refused at delete time: {install} — {why}")
                elif install_trash:
                    if _move_to_trash(tgt):
                        notes.append("game folder moved to Trash")
                        _NAGOLog.session(f"[remove] trashed game folder {tgt}")
                    else:
                        refused_install = tgt
                else:
                    if _rmtree_checked(tgt, lambda rp: _identity(tgt) == identities[str(tgt)]):
                        notes.append("game folder deleted")
                        _NAGOLog.session(f"[remove] deleted game folder {tgt}")
                    else:
                        notes.append("game folder couldn't be deleted")
            no_trash = []
            left = _wipe_paths(heavy, game, identities, no_trash=no_trash)
            if [p for p in left if p not in no_trash]:
                notes.append("some folders were kept because deletion was unsafe or failed")
            if no_trash or refused_install is not None:
                try:
                    self.trash_refused.emit(name, dict(
                        paths=no_trash, install=refused_install,
                        game=game, identities=identities))
                except RuntimeError:
                    pass
            if notes:
                try:
                    self.status_message.emit(f"Removed {name} — " + "; ".join(notes))
                except RuntimeError:
                    pass
            try:
                self.prefixes_changed.emit()
            except RuntimeError:
                pass

        threading.Thread(target=_work, daemon=True).start()

    def _offer_permanent_delete(self, name, job):
        """The Trash refused folders the user chose to delete (Remove). Ask
        once about deleting them for good rather than leaving orphans."""
        import html
        install, paths = job.get("install"), list(job.get("paths") or [])
        listed = ([install] if install is not None else []) + paths
        if not listed:
            return
        where = "<br>".join(f"<code>{html.escape(str(p))}</code>" for p in listed)
        box = NAGOMessageBox(
            "warning", "Trash Unavailable",
            f"These couldn't be moved to the Trash:<br><br>{where}"
            "<br><br>Delete them permanently instead? This can't be undone.",
            parent=self, buttons=("Delete Permanently", "Keep"), default_button="Keep",
            hold_buttons=("Delete Permanently",))
        box.exec()
        if box.result_label() != "Delete Permanently":
            self.status_message.emit(f"Removed {name} — kept what the Trash refused")
            return
        game, ids = job["game"], job["identities"]

        def _work():
            kept = []
            if install is not None:
                ok = (_install_delete_target(game)[0] == install
                      and _identity(install) == ids.get(str(install))
                      and _rmtree_checked(install, lambda rp: _identity(install) == ids.get(str(install))))
                if not ok:
                    kept.append(install)
            kept += _wipe_paths(paths, game, ids, permanent=True)
            for p in listed:
                if p not in kept:
                    _NAGOLog.session(f"[remove] deleted permanently (Trash refused) {p}")
            msg = (f"Removed {name} — deleted permanently" if not kept else
                   f"Removed {name} — {len(kept)} folder(s) couldn't be deleted")
            try:
                self.status_message.emit(msg)
                self.prefixes_changed.emit()
            except RuntimeError:
                pass
        threading.Thread(target=_work, daemon=True).start()

    def _delete_game(self, gid: int):
        if self._refuse_if_running(gid, "remove"):
            return
        game = self._entry_row(gid)
        if not game:
            return
        try:
            dlg = RemoveEntryDialog(game, bool(self._is_tool), self)
        except Exception as exc:
            NAGOMessageBox.critical(self, "Remove", str(exc))
            return
        dlg.exec()
        if not dlg._accepted:
            return
        ch = dlg.choice()
        name = game.get("name") or ""
        heavy = []
        for k in ("prefix", "shader", "comet", "backups"):
            heavy += [Path(p) for p in ch.get(k, [])]
        install = Path(ch["install"][0]) if ch.get("install") else None
        try:
            remove_row(game)
        except Exception as exc:
            NAGOMessageBox.critical(self, "Remove", f"Nothing was removed. {exc}")
            return
        self._drop_entry(game)
        self.status_message.emit(f"Removed {name}")
        _NAGOLog.session(f"[remove] {name} (id {gid}): " +
                         (", ".join(k for k in ch if k != "install_trash") or "entry only"))
        if heavy or install:
            self._wipe_in_background(name, heavy, install,
                                     bool(ch.get("install_trash")), game, dlg.identities)

    def _move_to_history(self, gid: int):
        """Archive the entry atomically. Save detection cannot prove a prefix is disposable."""
        if self._is_tool or self._refuse_if_running(gid, "move"):
            return
        game = self._entry_row(gid)
        if not game:
            return
        import html
        name = game.get("name") or ""
        if game.get("game_type") in ("proton", "gog"):
            box = NAGOMessageBox(
                "question", "Move to History",
                f"Move <b>{html.escape(name)}</b> to History?<br><br>"
                "NAGO will keep the Wine prefix and try to back up your saves.",
                parent=self, buttons=("Cancel", "Move"), default_button="Cancel")
            box.exec()
            if box.result_label() != "Move":
                return
        try:
            hid = history_add(game, remove=True)
        except Exception as e:
            _NAGOLog.session(f"[history] couldn't write the shell for {name}: {e}")
            NAGOMessageBox.critical(self, "Move to History",
                                    f"Couldn't save {name} to History, so nothing was changed.\n\n{e}")
            return
        self._drop_entry(dict(game, icon_path=""))
        self.status_message.emit(f"Moved {name} to History — backing up saves…")
        self.history_changed.emit()
        _NAGOLog.session(f"[history] moved {name} (id {gid}) → history row {hid}")

        def _after_backup(result: str):
            self.history_changed.emit()
            msg = {"ok": "saves backed up", "none": "no backup verified",
                   "failed": "save backup failed"}[result]
            if game.get("game_type") in ("proton", "gog"):
                msg += " — prefix kept"
            self.status_message.emit(f"Moved {name} to History — {msg}")

        self._history_backup(game, _after_backup)

    def _history_backup(self, game: dict, on_done) -> None:
        """Back up a game's saves after it moves to History: ludusavi when it
        knows the game, else the save paths set for it, else nothing.
        on_done('ok' | 'none' | 'failed') runs on the UI thread."""
        if not hasattr(self, "_hist_workers"):
            self._hist_workers = []
        name = game.get("name") or ""

        def _keep(w):
            self._hist_workers.append(w)
            w.finished.connect(lambda w=w: self._hist_workers.remove(w)
                               if w in self._hist_workers else None)

        def _manual() -> bool:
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
            w = ManualBackupWorker(game, paths)
            w.done.connect(lambda r: on_done("ok" if r.get("fileCount", 0) else "none"))
            w.failed.connect(lambda m: (_NAGOLog.session(f"[history] manual backup failed for {name}: {m}"),
                                        on_done("failed")))
            _keep(w)
            if not w.start_or_fail(w.failed.emit):
                self._hist_workers.remove(w)
            return True

        def _nothing(why: str):
            _NAGOLog.session(f"[history] {name}: {why}")
            if not _manual():
                on_done("none")

        if not int(game.get("use_ludusavi", 1) or 0) or not _engine.available():
            _nothing("custom save paths mode, or ludusavi not installed")
            return

        def _job(game=game):
            # Try the stored match first. The original prefix stays on disk.
            title = (game.get("ludusavi_title") or "").strip()
            if not title:
                m = _engine.match(game)
                if not m.title or not m.files:
                    return {"fileCount": 0, "title": m.title}
                title = m.title
            return _engine.backup(game, title, "manual")

        def _done(r: dict):
            if r.get("anyFailed"):
                on_done("failed")
                return
            n = int(r.get("fileCount", 0) or 0)
            if n < 1:
                _nothing(f"ludusavi found no files ({r.get('title') or 'no match'})")
                return
            _NAGOLog.session(f"[history] backed up {name} via ludusavi as "
                             f"'{r.get('title')}' ({n} files)")
            on_done("ok")

        def _failed(msg: str):
            # Ludusavi knows something here but couldn't back it up: the
            # stored save paths, or count it as failed.
            _NAGOLog.session(f"[history] ludusavi backup failed for {name}: {msg}")
            if not _manual():
                on_done("failed")

        run_job(_job, on_done=_done, on_failed=_failed)

    def _toggle_hide_game(self, game: dict):
        """Toggle the hidden flag for a game, then remove its card from the current view."""
        gid        = game["id"]
        new_hidden = 0 if game.get("hidden", 0) else 1
        try:
            con = db_con()
            con.execute("UPDATE games SET hidden=? WHERE id=?", (new_hidden, gid))
            con.commit()
            con.close()
        except Exception as e:
            _NAGOLog.session(f"[warn] _toggle_hide_game: DB update failed for game {gid}: {e}")
            return
        # Update in-memory record so the context menu label is correct next time
        for g in self._all_games:
            if g["id"] == gid:
                g["hidden"] = new_hidden
                break
        # The card no longer belongs in this view — re-filter in-place
        self._apply_filter(self._current_filter_text, self._current_category_id)

    def _kill_prefix_processes(self, game: dict):
        """Kill every Wine process left in this entry's prefix.

        Recovery for the case Force Terminate can't reach: umu-run exited (so
        the exit poll untracked the entry and the card shows not-running) but
        wine processes are still alive in the prefix — winedevice.exe is the
        classic offender. Symptoms are Delete Prefix failing on in-use files,
        winetricks hanging, or odd behaviour on relaunch.

        Deliberately blunt: this kills everything carrying WINEPREFIX=<pfx>
        regardless of who started it, because by definition NAGO no longer
        knows who owns these processes. The peer check below is what keeps it
        honest on shared prefixes."""
        gid   = game["id"]
        gname = game.get("name", "Game")
        if (game.get("game_type") or "") not in ("proton", "gog"):
            return
        try:
            pfx = str(resolve_prefix(game, persist=False))
        except PrefixLookupError as exc:
            NAGOMessageBox.warning(self, "Prefix Not Available", str(exc))
            return
        peers = self.lifecycle._prefix_peers_running(pfx, gid)
        n = _count_wineprefix_processes(pfx)
        if n <= 0:
            self.status_message.emit(f"No leftover processes in {gname}'s prefix")
            return

        _peer_warn = ""
        if peers:
            _peer_warn = (
                f"<br><br><b>{', '.join(peers)}</b> "
                f"{'is' if len(peers) == 1 else 'are'} currently running in this "
                f"same prefix and <b>will also be killed</b> — one wineserver "
                f"serves the whole prefix, so it can't be cleaned up without "
                f"taking them down too. Any unsaved progress will be lost."
            )
        box = NAGOMessageBox(
            "warning",
            "Kill Prefix Processes",
            f"Kill the {n} leftover process(es) in <b>{gname}</b>'s Wine prefix?"
            f"{_peer_warn}",
            parent=self,
            buttons=("Kill Processes", "Cancel"),
            default_button="Cancel",
        )
        box.exec()
        if box.result_label() != "Kill Processes":
            return

        _NAGOLog.launch(
            f"[kill-prefix] {gname}: {n} process(es) found in {pfx}"
            + (f" — also killing running: {', '.join(peers)}" if peers else ""))
        # Daemon thread: wineserver -k has a 5s timeout and this is a Qt slot
        # on the UI thread — same reasoning as Force Terminate's sweep.
        _kill_wineserver_for_prefix_async(
            pfx, log_fn=lambda msg, _g=gname: _NAGOLog.launch(f"[kill-prefix] {_g}: {msg}"))
        self.status_message.emit(f"Killing leftover processes in {gname}'s prefix…")

    def _delete_prefix(self, game: dict):
        """Trash this entry's prefix after the safety checks. Entries that
        share it don't block it, but are named in the confirmation."""
        import html
        gid = game["id"]
        gname = game.get("name", "Game")
        plan = prefix_delete_plan(game)
        pfx, why, sharers = plan["pfx"], plan["why"], plan["sharers"]
        if pfx is None:
            # Say which check stopped it: one catch-all sentence for all of
            # them left no way to tell (or fix) what was wrong.
            try:
                where = str(resolve_prefix(game, persist=False))
            except Exception:
                where = ""
            NAGOMessageBox.warning(
                self, "Prefix kept", html.escape(why)
                + (f"<br><br><code>{html.escape(where)}</code>" if where else ""))
            return
        identity = _identity(pfx)
        pfx_str = str(pfx)

        # Never delete a prefix something is still running in.
        def running_entries_reason():
            try:
                names = [gname] if self.lifecycle.busy(gid) else []
                names.extend(self.lifecycle._prefix_peers_running(pfx_str, gid))
            except Exception:
                return "NAGO couldn't check which games are running. Please try again."
            if names:
                return f"Close {', '.join(names)} before deleting this prefix."
            return ""

        reason = running_entries_reason() or prefix_in_use_reason(pfx)
        if reason:
            NAGOMessageBox(
                "warning", "Prefix In Use",
                f"{html.escape(reason)}<br><br><code>{html.escape(pfx_str)}</code>",
                parent=self).exec()
            return

        shared_html = ""
        if sharers:
            _names = ", ".join(f"<b>{html.escape(n)}</b>" for n in sharers)
            shared_html = (
                f"<br><br>{_names} {'uses' if len(sharers) == 1 else 'use'} this prefix too "
                f"and {'loses' if len(sharers) == 1 else 'lose'} what's in it as well. "
                f"Anything installed inside it (a launcher, say) has to be installed again.")
        warn_html = (
            f"Move the Wine prefix for <b>{html.escape(gname)}</b> to the Trash?"
            "<br><br>This includes any installed games and saves inside it."
            f"{shared_html}"
            f"<br><br><code>{html.escape(pfx_str)}</code>")
        box = NAGOMessageBox(
            "warning", "Delete Prefix", warn_html,
            parent=self, buttons=("Delete", "Cancel"), default_button="Cancel",
            hold_buttons=("Delete",),
        )
        box.exec()
        if box.result_label() != "Delete":
            return

        try:
            from .recovery import snapshot
            snapshot("delete-prefix", name=gname, entry_id=gid)
            current = self._entry_row(gid)
            again = prefix_delete_plan(current) if current else {}
            # Same folder, same sharers as confirmed: a new one since the
            # question was asked has to be asked about.
            if (not identity or not current or again.get("pfx") != pfx
                    or again.get("confirmed") != plan["confirmed"]
                    or _identity(pfx) != identity):
                raise RuntimeError("The prefix or its users changed. Please check again.")
            reason = running_entries_reason()
            if reason:
                raise RuntimeError(html.escape(reason))
            _how = _trash_or_delete_path(pfx, exclude_id=gid, confirmed=plan["confirmed"])
            if _how == "failed":
                # Unsafe now (in use, changed, new sharer) → refuse as before.
                # Safe but the Trash said no → ask about deleting for good
                # instead of keeping it: kept prefixes became orphans.
                def _safe(rp=None):
                    return (_identity(pfx) == identity and not prefix_in_use_reason(pfx)
                            and _safe_prefix_folder(pfx, gid, confirmed=plan["confirmed"]))
                if not _safe():
                    raise RuntimeError("The prefix is in use or changed. The folder was kept.")
                ask = NAGOMessageBox(
                    "warning", "Trash Unavailable",
                    "The prefix couldn't be moved to the Trash.<br><br>"
                    f"<code>{html.escape(pfx_str)}</code><br><br>"
                    "Delete it permanently instead? This can't be undone.",
                    parent=self, buttons=("Delete Permanently", "Keep"), default_button="Keep",
            hold_buttons=("Delete Permanently",))
                ask.exec()
                if ask.result_label() != "Delete Permanently":
                    return
                if not _rmtree_checked(pfx, lambda rp: _safe()):
                    raise RuntimeError("The prefix couldn't be deleted. See the session log.")
                _NAGOLog.session(f"[prefix] deleted permanently (Trash refused) {pfx}")
            self.status_message.emit(f"Prefix deleted: {gname}")
            self.prefixes_changed.emit()
        except Exception as e:
            NAGOMessageBox(
                "critical", "Delete Failed",
                f"Could not delete prefix:<br><code>{e}</code>",
                parent=self,
            ).exec()

    def _run_file_in_prefix(self, game: dict):
        """Run with the saved runner, prefix and environment from the card."""
        gid   = game["id"]
        gname = game.get("name", "Game")

        if gid in self._prefix_run_workers:
            # Already running — menu would have shown Stop instead, but
            # guard anyway in case of a stale click.
            return

        # Runner first: umu for Proton, system wine for System Wine entries.
        try:
            runner = windows_runner(configured_proton(game, self.config), self.config)
        except LaunchAbort as exc:
            NAGOMessageBox.warning(self, exc.title, exc.text)
            return
        umu_bin = runner.binary

        downloads = Path.home() / "Downloads"
        fallback_dir = str(downloads) if downloads.exists() else str(Path.home())
        start_dir = browse_dir(fallback_dir)
        exe_path, _ = QFileDialog.getOpenFileName(
            self, "Select File to Run in Prefix", start_dir,
            "Windows files (*.exe *.msi *.bat *.cmd);;All files (*)"
        )
        if not exe_path:
            return
        remember_browse_dir(self.config, exe_path)

        # Prefix resolution — resolve_prefix(), the same as the game launch, so
        # this can never install into a different folder than the game runs in.
        # Only the prefix folder itself is created on demand; a missing parent
        # (unmounted drive, deleted custom folder) aborts instead. See
        # prepare_prefix_for_run.
        pfx, _pfx_err = prepare_prefix_for_run(game)
        if _pfx_err:
            NAGOMessageBox.warning(self, "Prefix Not Available", _pfx_err)
            return

        proton_arg = runner.proton_arg
        _busy_with = _nago_entries_running_in_prefix(pfx)
        raw_env = (game.get("env_vars") or "").strip()
        env, blocked = prefix_tool_env(
            runner, pfx, raw_env, exe=exe_path,
            also_share=(game.get("exe_path"), game.get("install_dir")),
            peers=_busy_with, japanese=game.get("vn_jp_locale"),
        )
        if game.get("vn_jp_locale"):
            _NAGOLog.launch("[run-in-prefix] Japanese locale on (LANG=ja_JP.UTF-8)")
        if blocked:
            self.status_message.emit(
                f"Ignored {len(blocked)} reserved env var(s): {', '.join(blocked)}"
            )
        # Settings › Wine & Proton scaling rule, for this run only (see
        # wine_reg._prefix_run_scale). Games pass their exe so picking the
        # game itself is never scaled; a Utility's own exe is fair game.
        _dpi_gen, _worker_dpi, _dpi_note = _prefix_run_scale(
            pfx, exe_path, "" if game.get("is_tool") else (game.get("exe_path") or ""),
            _busy_with, native_wine=runner.kind == "wine")

        cwd = str(Path(exe_path).parent)
        worker = _RunInPrefixWorker(umu_bin, exe_path, env, cwd,
                                    native_wine=runner.kind == "wine",
                                    pre_dpi=_worker_dpi, pfx=pfx)
        exe_name = Path(exe_path).name
        card = self._cards.get(gid)

        def _clear_running():
            self._prefix_run_workers.pop(gid, None)
            if card is not None:
                card.set_prefix_running(False)
            if _dpi_gen is not None:
                # Off the UI thread: waits for the prefix to go idle first.
                threading.Thread(
                    target=_restore_tool_dpi,
                    args=(umu_bin, env, "", pfx, _dpi_gen),
                    kwargs={"log_fn": _NAGOLog.prefix_run},
                    daemon=True).start()

        def _on_done():
            _clear_running()
            _rc = worker.returncode
            if _rc in (0, None):
                self.status_message.emit(f"Finished running {exe_name} in {gname}'s prefix")
            else:
                self.status_message.emit(
                    f"{exe_name} exited with code {_rc} in {gname}'s prefix — see Logs ▸ Run in Prefix")
            _prefix_run_log_footer(gname, _prefix_run_exit_status(_rc))

        def _on_failed(err: str):
            _clear_running()
            NAGOMessageBox.warning(self, "Run in Prefix Failed", f"Failed to run {exe_name}:\n{err}")
            _prefix_run_log_footer(gname, f"failed: {err}")

        def _on_cancelled():
            _clear_running()
            self.status_message.emit(f"Force-terminated {exe_name} in {gname}'s prefix")
            _prefix_run_log_footer(gname, "force-terminated")

        worker.finished_ok.connect(_on_done)
        worker.failed.connect(_on_failed)
        worker.cancelled.connect(_on_cancelled)
        worker.finished.connect(worker.deleteLater)
        if not worker.start_or_fail(_on_failed):
            return
        self._prefix_run_workers[gid] = worker
        if card is not None:
            card.set_prefix_running(True)

        self.status_message.emit(f"Running {exe_name} in {gname}'s prefix…")
        _NAGOLog.launch(f"[run-in-prefix] {exe_name} → prefix={pfx}  proton={proton_arg}  runner={umu_bin}  game_id={gid}")
        _prefix_run_log_header(gname, exe_path, pfx, proton_arg, umu_bin, raw_env,
                                share_paths=env.get("STEAM_COMPAT_LIBRARY_PATHS", ""))
        if _dpi_note:
            # Under the header, in Logs › Run in Prefix — where the dialog's
            # run and the worker put their Scale lines too.
            _NAGOLog.prefix_run(f"[run-in-prefix] {_dpi_note}")

    def _stop_prefix_run(self, game: dict):
        """Right-click 'Stop Run in Prefix' — force-terminate the worker
        started by _run_file_in_prefix() for this game. Same killpg +
        wineserver cleanup the worker's terminate_now() already does for
        the dialog button's Stop path."""
        gid = game["id"]
        worker = self._prefix_run_workers.get(gid)
        if worker is not None:
            worker.terminate_now()

    def _reorder_games(self, src_id: int, target_id: int):
        """Move src_id to just before target_id in the sort order.
        target_id == -1 means append at end.
        Persists sort_pos as clean contiguous integers."""
        cat_id = self._current_category_id
        new_order = library_model.move_before([g["id"] for g in self._games], src_id, target_id)
        if new_order is None:
            return

        con = db_con()
        try:
            positions = db_category_positions(con, cat_id) if cat_id is not None else None
            scope = library_model.category_order(self._all_games, positions)
            full_order = library_model.replace_visible_slots(scope, new_order)
            if full_order is None:
                return
            if cat_id is None:
                con.executemany("UPDATE games SET sort_pos=? WHERE id=?", enumerate(full_order))
            else:
                con.executemany(
                    "UPDATE game_categories SET sort_pos=? WHERE game_id=? AND category_id=?",
                    ((pos, gid, cat_id) for pos, gid in enumerate(full_order))
                )
            con.commit()
        finally:
            con.close()

        by_id = {g["id"]: g for g in self._all_games}
        self._games[:] = [by_id[gid] for gid in new_order]
        if cat_id is None:
            self._all_games[:] = [by_id[gid] for gid in full_order]
            for pos, game in enumerate(self._all_games):
                game["sort_pos"] = pos

        # Reflow positions without destroying widgets
        self._reflow()

    def pick_cover(self, game: dict):
        """Right-click › Change Art…: the Game art window, saved straight to
        the game (no Edit dialog in between). Opens without an API key too —
        local files still work."""
        key = clean_sgdb_key(get_setting("sgdb_key", self.config))
        row = self._entry_row(game["id"]) or game
        def _cur(k):
            v = (row.get(k) or "").strip()
            return v if v and v != "-" and Path(v).exists() else ""
        dlg = ArtPickerDialog(key, game["name"],
                              {"cover": _cur("cover_path"), "hero": _cur("hero_path"),
                               "icon": _cur("icon_path")}, self.parent(),
                              current_src={k: row.get(f"{k}_src") or ""
                                           for k in ("cover", "hero", "icon")},
                              icons=not (row.get("is_tool") or game.get("is_tool")))
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        ch = dlg.choice()
        sel = ch.get("cover")
        if sel:
            if sel[0] == "url":
                self._download_cover(sel[1], game)
                _w = getattr(self, "_dw", None)
                if _w is not None:
                    _w.cover_downloaded.connect(
                        lambda _g, _p, u=sel[1], gid=game["id"]: _set_art_src(gid, "cover", u))
            elif sel[0] == "local":
                self._use_local_cover(sel[1], game)
                _set_art_src(game["id"], "cover", "")
            else:
                self._clear_cover_art(game)
                _set_art_src(game["id"], "cover", "")
        for kind in ("hero", "icon"):
            if ch.get(kind):
                self._save_art_direct(row, kind, ch[kind], key)

    def _save_art_direct(self, game: dict, kind: str, sel, key: str):
        """Hero or icon from the right-click art window, written to the game
        now. Files: heroes/<slug>_<id>.jpg, icons/<slug>_<id>.png."""
        gid, name = game["id"], game.get("name") or "game"
        col = "hero_path" if kind == "hero" else "icon_path"

        def _store(path: str):
            try:
                con = db_con()
                old = con.execute(f"SELECT {col} FROM games WHERE id=?", (gid,)).fetchone()
                old = (old[0] if old else "") or ""
                con.execute(f"UPDATE games SET {col}=? WHERE id=?", (path, gid))
                con.commit()
                con.close()
                if old and old != path:
                    _op = Path(old)
                    if _op.exists() and ART_PATH in _op.parents:
                        _op.unlink()
            except Exception as e:
                _NAGOLog.session(f"[warn] saving {kind} for game {gid}: {e}")
                return
            for g in self._all_games:
                if g["id"] == gid:
                    g[col] = path
            _set_art_src(gid, kind, _art_src_of(sel) or "")
            self.status_message.emit(f"{'Hero' if kind == 'hero' else 'Icon'} saved")

        if sel[0] == "clear":
            _store("")
            return
        if sel[0] == "local":
            try:
                if kind == "icon":
                    _store(_save_icon_bytes(Path(sel[1]).read_bytes(), gid, name))
                else:
                    (ART_PATH / "heroes").mkdir(parents=True, exist_ok=True)
                    dest = ART_PATH / "heroes" / f"{slugify(name)}_{gid}.jpg"
                    _Img = _pil_image()
                    img = _Img.open(sel[1]).convert("RGB")
                    if img.width > 1600:
                        img = img.resize((1600, max(1, round(img.height * 1600 / img.width))),
                                         getattr(getattr(_Img, "Resampling", _Img), "LANCZOS"))
                    img.save(str(dest), "JPEG", quality=88, optimize=True)
                    _store(str(dest))
            except Exception as e:
                self.status_message.emit(f"{kind.title()} error: {e}")
            return
        if not hasattr(self, "_art_workers"):
            self._art_workers = set()
        w = SGDBWorker(key)
        self._art_workers.add(w)
        w.finished.connect(lambda w=w: self._art_workers.discard(w))
        w.finished.connect(w.deleteLater)
        w.error.connect(lambda e: self.status_message.emit(f"{kind.title()} error: {e}"))
        if kind == "hero":
            w.hero_downloaded.connect(lambda _g, p: _store(p))
            w.download_hero(sel[1], gid, name)
        else:
            w.icon_downloaded.connect(lambda _g, p: _store(p))
            w.download_icon(sel[1], gid, name)

    def _download_cover(self, url: str, game: dict):
        self.status_message.emit("Downloading cover…")
        if hasattr(self, "_dw") and self._dw is not None:
            # Old code did quit()+deleteLater() here — broken for this worker:
            # SGDBWorker.run() blocks inside requests.get (up to a 30s cover
            # download), so quit() (which only stops a Qt event loop) does
            # nothing, and deleteLater() then destroys a still-running thread,
            # which Qt turns into a fatal abort. stop_safely() disconnects,
            # waits briefly, and parks it to finish detached if it's still
            # mid-download — the same crash-proof teardown every worker now
            # has from the _NAGOThread base.
            self._dw.stop_safely()
            self._dw = None
        self._dw = SGDBWorker(get_setting("sgdb_key", self.config))
        self._dw.cover_downloaded.connect(self._on_cover_downloaded)
        self._dw.error.connect(lambda e: (
            self.status_message.emit(f"Cover error: {e}"),
            _NAGOLog.session(f"[warn] Auto cover fetch failed: {e}"),
        ))
        self._dw.finished.connect(self._dw.deleteLater)
        self._dw.download_cover(url, game["id"], game.get("name", ""))

    def _refresh_single_cover(self, gid: int, path: str):
        """Load and display a cover on a single card without a full reload."""
        if gid not in self._cards:
            return
        screen = self.screen() or QApplication.primaryScreen()
        dpr    = screen.devicePixelRatio() if screen else 1.0
        # Pass the CURRENT generation without incrementing — bumping it here
        # would orphan an in-flight full-rebuild worker's remaining covers.
        # Carrying the current gen means this refresh is correctly dropped in
        # _on_thumb_loaded if a rebuild supersedes it before delivery.
        tw = ThumbnailWorker([(gid, path)], theme.CARD_W, theme.COVER_H,
                             theme.COVER_RADIUS, dpr, self._thumb_gen,
                             scrim=getattr(self, "_thumb_scrim", True))
        tw.loaded.connect(self._on_thumb_loaded)
        # Remove from the live-workers list only after the thread is fully done,
        # then let deleteLater clean up the Qt object.  Storing in a list (not a
        # single slot) prevents a second call from GC-ing a still-running thread.
        tw.finished.connect(lambda: self._single_cover_workers.discard(tw))
        tw.finished.connect(tw.deleteLater)
        self._single_cover_workers.add(tw)
        tw.start()

    def _on_cover_downloaded(self, gid: int, path: str):
        con = db_con()
        # Delete old cover file if different from the new one
        row = con.execute("SELECT cover_path FROM games WHERE id=?", (gid,)).fetchone()
        if row and row[0] and row[0] != path:
            try:
                p = Path(row[0])
                if p.exists() and ART_PATH in p.parents:
                    p.unlink()
            except Exception as e:
                _NAGOLog.session(f"[warn] _on_cover_downloaded: failed to delete old cover for game {gid}: {e}")
        # Persist the new path — this write went missing at some point (the
        # bare commit below was the tell). Without it the cover only lived in
        # _all_games: Edit Game (which re-reads the DB) showed no cover, and
        # Save Changes then wiped it off the card via _set_placeholder.
        con.execute("UPDATE games SET cover_path=? WHERE id=?", (path, gid))
        con.commit()
        con.close()
        for g in self._all_games:
            if g["id"] == gid:
                g["cover_path"] = path
                break
        self.status_message.emit("Cover saved!")
        self._refresh_single_cover(gid, path)

    def _use_local_cover(self, src_path: str, game: dict):
        """Copy a local image into the NAGO artwork folder and update the DB."""
        try:
            ART_PATH.mkdir(parents=True, exist_ok=True)
            slug = slugify(game.get("name", "game"))
            filename = f"{slug}_{game['id']}.png"
            out_path = ART_PATH / filename
            img = _pil_image().open(src_path).convert("RGBA")
            img.save(str(out_path), "PNG")
            con = db_con()
            # Delete old cover if different
            old = game.get("cover_path", "")
            if old and old != str(out_path):
                try:
                    p = Path(old)
                    if p.exists() and ART_PATH in p.parents:
                        p.unlink()
                except Exception as e:
                    _NAGOLog.session(f"[warn] _use_local_cover: failed to delete old cover for game {game.get('id')}: {e}")
            # Persist — same lost write as _on_cover_downloaded (see there).
            con.execute("UPDATE games SET cover_path=? WHERE id=?",
                        (str(out_path), game["id"]))
            con.commit()
            con.close()
            for g in self._all_games:
                if g["id"] == game["id"]:
                    g["cover_path"] = str(out_path)
                    break
            self.status_message.emit("Cover saved!")
            self._refresh_single_cover(game["id"], str(out_path))
        except Exception as e:
            self.status_message.emit(f"Cover error: {e}")


    def _clear_cover_art(self, game: dict):
        """Remove cover art — clear DB and delete file if it's in NAGO's artwork folder."""
        old_path = game.get("cover_path", "")
        con = db_con()
        con.execute("UPDATE games SET cover_path='' WHERE id=?", (game["id"],))
        con.commit()
        con.close()
        if old_path:
            try:
                p = Path(old_path)
                if p.exists() and ART_PATH in p.parents:
                    p.unlink()
            except Exception as e:
                _NAGOLog.session(f"[warn] _clear_cover_art: failed to delete cover for game {game.get('id')}: {e}")
        gid = game["id"]
        for g in self._all_games:
            if g["id"] == gid:
                g["cover_path"] = ""
                break
        if gid in self._cards:
            self._cards[gid]._set_placeholder()


# ── Category Assign Dialog (shown when editing/adding a game) ─────────────────
class CategoryAssignDialog(_NAGODialog):
    """Checkboxes for all categories; used inside GameDialog."""
    def __init__(self, selected_ids: list[int], parent=None):
        super().__init__(parent)
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setMinimumWidth(320 + self._SHADOW * 2)
        self._checks: dict[int, NAGOCheckBox] = {}

        outer = QVBoxLayout(self)
        outer.setContentsMargins(self._SHADOW, self._SHADOW, self._SHADOW, self._SHADOW)
        outer.setSpacing(0)
        root = QFrame()
        root.setObjectName("dialogRoot")
        outer.addWidget(root)

        layout = QVBoxLayout(root)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(10)

        title = QLabel("Assign Categories")
        title.setObjectName("dlgTitle")
        layout.addWidget(title)

        cats = db_get_categories()
        if cats:
            for cat in cats:
                cb = NAGOCheckBox(cat["name"])
                cb.setChecked(cat["id"] in selected_ids)
                self._checks[cat["id"]] = cb
                layout.addWidget(cb)
        else:
            layout.addWidget(QLabel("No categories yet — add some in the sidebar."))

        layout.addSpacing(8)
        btn_row = QHBoxLayout()
        cancel = QPushButton("  Cancel"); cancel.setObjectName("secondary")
        cancel.setIcon(ph_icon("x", 22))
        cancel.clicked.connect(self.reject)
        ok = QPushButton("Done"); ok.setObjectName("primary")
        ok.clicked.connect(self.accept)
        btn_row.addWidget(cancel); btn_row.addStretch(); btn_row.addWidget(ok)
        layout.addLayout(btn_row)

    def selected_ids(self) -> list[int]:
        return [cid for cid, cb in self._checks.items() if cb.isChecked()]


# ── Drag-bar widget for frameless window movement ─────────────────────────────
class DragBar(QWidget):
    """Topbar that drags the window using the window manager."""
    def __init__(self, main_window, parent=None):
        super().__init__(parent)
        self._win = main_window
        self.setMouseTracking(True)

    def _is_interactive_child(self, pos) -> bool:
        child = self.childAt(pos)
        while child is not None and child is not self:
            if isinstance(child, (QPushButton, QLineEdit, QComboBox)):
                return True
            child = child.parentWidget()
        return False

    def mouseMoveEvent(self, event):
        if self._is_interactive_child(event.position().toPoint()):
            event.ignore()
        else:
            super().mouseMoveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            if not self._is_interactive_child(event.position().toPoint()):
                # Use the system window manager to move the window
                handle = self._win.windowHandle()
                if handle is not None:
                    handle.startSystemMove()
                    event.accept()
                    return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            if not self._is_interactive_child(event.position().toPoint()):
                self._win._toggle_max()
                event.accept()
                return
        super().mouseDoubleClickEvent(event)
