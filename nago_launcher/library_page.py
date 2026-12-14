"""LibraryPage: the main library view, game launching and management."""

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

from PyQt6.QtCore import pyqtSignal, QEvent, Qt, QTimer
from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import (
    QApplication, QComboBox, QDialog, QFileDialog, QFrame, QHBoxLayout, QLabel,
    QLineEdit, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from .common import (
    _fmt_stamp_short, _pil_image, _util, _utils, ART_PATH,
    NAGO_HOME, UTIL_NOUN,
)
from .logs import _NAGOLog
from .db import (
    _save_icon_bytes, db_con, db_get_categories, db_get_game_categories,
    db_set_game_categories, load_config, merge_save_config,
)
from .gog import (
    _comet_reap, _parse_upscale_crop, _upscaler_log_pump, COMET_PORT,
    SYSTEM_WINE_SENTINEL, UMU_DEFAULT_SENTINEL,
)
from .theme import _set_card_style_flags, DEFAULT_ACCENT
from .icons import ph_icon
from .widgets_base import _NAGODialog, NAGOCheckBox, NAGOMessageBox, NAGOSmoothScroller
from .prefix import (
    _norm_prefix_path, _set_pdeathsig_sigterm, _trash_or_delete_path,
    apply_user_env, derive_prefix_path, find_prefix_references, find_umu_run,
    locked_folder_warnings, no_wine_menu_entries, no_xalia,
    prepare_prefix_for_run, resolve_prefix, slugify,
)
from .optiscaler import optiscaler_forget_game, optiscaler_sweep_stale
from .display import _HDR_HOLDERS, _join_shell, invalidate_display_probe
from .tools import SteamPlaytimeWorker, _umu_mark
from . import backup_engine as _engine
from .backup_ui import run_job
from .saves_ui import (
    ManualBackupWorker,
)
from .proton import resolve_proton_value
from .processes import (
    _any_pid_alive, _count_wineprefix_processes, _DX_APIS, _DX_DDRAW_SETTLED,
    _dx_game_pid, _DX_RULES, _DX_SCAN_AT, _dx_scan_maps, _dx_verdict,
    _kill_steam_appid_processes, _kill_wineprefix_processes,
    _kill_wineserver_for_prefix, _kill_wineserver_for_prefix_async,
    _nago_entries_running_in_prefix, _prefix_run_env, _prefix_run_exit_status,
    _prefix_run_log_footer, _prefix_run_log_header, _proc_tree_pids,
    _resolve_prefix_run_runner, _steam_app_busy, _steam_app_pids,
    _steam_running_pid_map,
)
from .wine_reg import (
    _prefix_run_scale, _prefix_service_images, _restore_tool_dpi,
    _SVC_GRACE_S, _SVC_KILL_AFTER_S,
    _wine_procs_by_prefix,
)
from .run_in_prefix import _fire_steam_exit_post_cmd_async, _RunInPrefixWorker
from .library_grid import _LibraryGrid
from .removal import (
    _comet_gameplay_dirs, _db_rows, _game_backup_dirs, _install_delete_target,
    _install_inside, _move_to_trash, _pending_wipes, _prefix_wipe_target,
    _rmtree_checked, _set_pending_wipes, _shader_cache_target, _wipe_entry_data,
    _wipe_paths, history_add, history_keep_icon, RemoveEntryDialog,
)
from .art_workers import _thumb_cache_path, SGDBWorker, ThumbnailWorker
from .cards import GameCard
from .game_dialog import GameDialog
from .art_dialogs import _art_src_of, _set_art_src, ArtPickerDialog
from .launch_build import fill_plan, LaunchAbort, new_plan, runner_flags
from . import theme  # live settings: read as theme.NAME so changes are seen


# ── Library Page ───────────────────────────────────────────────────────────────
class LibraryPage(QWidget):
    status_message = pyqtSignal(str)
    status_warning = pyqtSignal(str)   # same bar, in amber: something to fix
    launch_notes_changed = pyqtSignal()   # the Game log's head gained lines
    _clash_result = pyqtSignal(int, str, object)
    _umu_started = pyqtSignal(object)
    _timing_result = pyqtSignal(int, str)
    game_launched  = pyqtSignal(str)   # emitted after a game process starts, carries log path
    game_exited    = pyqtSignal(int)   # a Popen-tracked game/tool process ended (its id)
    running_changed = pyqtSignal()     # the set from running_ids() changed (sidebar dots)
    # Graphics API hint: a scan thread's final answer (gid, dx_seen, dx_key).
    _dx_result     = pyqtSignal(int, str, str)
    prefixes_changed = pyqtSignal()
    view_count = pyqtSignal(int)      # entries in this view, search ignored (-1 = loading)    # a prefix folder was deleted from here
    history_changed  = pyqtSignal()    # a game moved to History from here
    _wipes_done      = pyqtSignal(list, list)   # (attempted, left) — UI thread
    converted      = pyqtSignal()      # emitted when an entry flips is_tool (Library<->Tools)

    def __init__(self, config: dict, parent=None, is_tool: int = 0):
        super().__init__(parent)
        self.config = config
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
        # Track which games are currently running.
        # Maps game_id -> (subprocess.Popen, post_exit_cmd_string).
        # A QTimer polls every 2 seconds to clean up entries whose process exited
        # and to fire the post-exit hook command.
        self._running_games: dict[int, tuple] = {}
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
        # Maps game_id -> _LaunchPrepWorker while phase-1 prep runs.
        self._launch_prep_workers: dict[int, object] = {}
        # Play-click time per gid, for the 'NAGO prep' line in the launch log.
        self._launch_clicked: dict[int, float] = {}
        # HDR holders: game_id -> the restore command its launch owns. The
        # module-level _HDR_HOLDERS, aliased (not copied) so the Library and
        # Tools pages share it — a game on one page must keep the monitor in
        # HDR while a tool on the other exits. Released via _release_hdr.
        self._hdr_games: dict[int, str] = _HDR_HOLDERS
        # Maps game_id -> _RunInPrefixWorker for right-click "Run File in Prefix"
        # runs kicked off from the card menu. Separate from _running_games (the
        # actual game launches) — a tool/installer can run in a game's prefix
        # independently of whether the game itself is running.
        self._prefix_run_workers: dict[int, "_RunInPrefixWorker"] = {}
        self._auto_bk_workers: dict[int, list] = {}  # gid → [worker, ...] kept alive until done
        self._wipes_done.connect(self._on_wipes_done)
        # Track Steam-type games separately. Popen exits immediately after handing
        # off the steam:// URL, so we watch registry.vdf instead.
        # Maps appid_str -> (game_id, post_exit_cmd_string, launched_at_monotonic).
        self._steam_watched: dict[str, tuple] = {}
        # appids confirmed running at least once this launch. The exit used to
        # read the card's is_running, which a library rebuild resets — a game
        # closing right after a rebuild was then treated as "never started".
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
        self._pt_checkpoint_at = time.monotonic()
        # Graphics API hint: gid -> scan state while a running game is being
        # checked (see _dx_arm). Empty for games whose answer is cached.
        self._dx_watch: dict[int, dict] = {}
        self._umu_started.connect(_umu_mark, Qt.ConnectionType.QueuedConnection)
        self._timing_result.connect(self._store_timing)
        self._dx_result.connect(self._dx_store)
        # Duplicate-name check (case_clash.py): one per launch, off the UI
        # thread. The token drops a result that lands after a newer launch.
        self._clash_result.connect(self._clash_store)
        # Maps game_id -> upscaler subprocess.Popen (killed when game exits).
        self._upscale_procs: dict[int, object] = {}
        self._upscaler_worker = None   # _UpscalerLaunchWorker, if one is running
        self._single_cover_workers: set = set()  # keeps refs alive until threads finish
        self._steam_exit_workers: set = set()    # keeps per-exit Steam playtime workers alive until done
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(2000)
        self._poll_timer.timeout.connect(self._poll_running_games)
        self._poll_timer.timeout.connect(self._notify_running)   # after the poll's own work
        self._running_sig: frozenset = frozenset()
        # NOT started here — the poll only has work while a game is being
        # tracked. _ensure_poll_running() starts it at launch time;
        # _poll_running_games stops it when the last tracked game exits.
        # A permanently-running 2s timer costs nothing measurable but blocks
        # CPU deep-idle for no reason while the library just sits open.
        self._build()
        # First load of the cards: MainWindow calls _initial_reload right after
        # the window's first frame. This used to be a 0 ms timer, meant to let
        # the window paint first — but a 0 ms timer fires before the compositor
        # has shown the window, so both grids (cards, DB, cover worker) were
        # built while the user was still looking at nothing. The timer below
        # is only a fallback for a page whose window never reports a frame.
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
        self.container.set_accent(self.config.get("accent_color", DEFAULT_ACCENT))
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
        self._smooth.enabled = bool(self.config.get("smooth_scroll", True))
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

        # Create a card for every game — all hidden until _apply_filter positions them
        for game in self._all_games:
            card = self._make_card(game)
            card.setVisible(False)
            self._cards[game["id"]] = card
            if game["id"] in self._running_games:
                card.set_running(True)
            elif game["id"] in self._launching_games:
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
        """Show/hide existing cards to match the current view + search.
        No DB access, no widget creation. Safe to call on every keystroke."""
        self._current_category_id = category_id
        self._current_filter_text = filter_text

        ft = filter_text.lower()

        if category_id is not None:
            con = db_con()
            rows = con.execute(
                "SELECT game_id, sort_pos FROM game_categories WHERE category_id=?",
                (category_id,)
            ).fetchall()
            con.close()
            cat_sort = {gid: pos for gid, pos in rows}
            visible = [
                g for g in self._all_games
                if g["id"] in cat_sort
                and (not ft or ft in g["name"].lower())
                and (self._show_hidden == bool(g.get("hidden", 0)))
            ]
            visible.sort(key=lambda g: (cat_sort[g["id"]], g["name"].lower()))
        else:
            visible = [
                g for g in self._all_games
                if (not ft or ft in g["name"].lower())
                and (self._show_hidden == bool(g.get("hidden", 0)))
            ]

        self._games = visible
        # The top bar's count: what this view holds, whatever is typed in the
        # search box (with "show hidden" on, the view is the hidden ones).
        if ft:
            _in_view = (lambda g: g["id"] in cat_sort) if category_id is not None else (lambda g: True)
            total = sum(1 for g in self._all_games
                        if _in_view(g) and self._show_hidden == bool(g.get("hidden", 0)))
        else:
            total = len(visible)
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
                if ft:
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
                # Reparent new cards to container (first time they appear)
                for game in visible:
                    card = self._cards.get(game["id"])
                    if card and card.parent() is not self.container:
                        card.setParent(self.container)
                ordered = [self._cards[g["id"]] for g in visible if g["id"] in self._cards]
                self.container.reflow(ordered, self._flow_width())
        finally:
            self.container.setUpdatesEnabled(True)

    def _startup_steam_sync(self):
        """Launch a background Steam playtime fetch. Called once at startup."""
        key = self.config.get("steam_api_key", "").strip()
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

    def _launch_game(self, game: dict):
        # Phase 1 of 2 — guard, then run all blocking pre-launch work
        # (HDR probes/enable, pre-launch cmd, gamescope probes) in a
        # _LaunchPrepWorker thread. Phase 2 (_launch_game_phase2) continues
        # on the main thread once prep is done. Split so a hung pre-launch
        # command or stalled display probe can no longer freeze the UI —
        # previously up to ~57s of accumulated subprocess timeouts ran
        # inline on the Qt main thread.
        from .launch import _LaunchPrepWorker  # late import: launch imports this module
        gid = game.get("id")
        if (gid in self._running_games
                or gid in self._launching_games
                or any(e[0] == gid for e in self._steam_watched.values())):
            # Say why. This used to return in total silence, which made a
            # wedged tracker indistinguishable from a broken launch: the card
            # showed running, Play did nothing, and nothing anywhere recorded
            # a reason. Name the condition in both the log and the status bar.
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
        # Everything that can stop a launch is checked HERE, before prep
        # touches the display or runs the user's pre-launch command. Phase 2
        # used to discover a missing Steam / appid / umu / Wine, or the user
        # cancelling the NW.js question, only after HDR had already been
        # switched on — and several of those returns left it on.
        clicked = time.monotonic()
        _pre_notes = self._preflight_launch(game)
        if _pre_notes is None:
            return
        self._launching_games.add(gid)
        self._launch_clicked[gid] = clicked
        self._set_card_running(gid, False, launching=True)
        self.status_message.emit(f"Launching {game['name']}…")
        # Start this launch's record now, so lines the prep worker logs (HDR
        # timeouts, pre-launch command failures, gamescope probe fallbacks)
        # survive into it as 'Pre-launch notes'. Phase 2 used to clear here
        # and silently dropped them.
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
        self._set_card_running(gid, False)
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

        if gtype == "steam":
            if not (game.get("exe_path") or "").strip():
                _NAGOLog.session(f"[warn] launch cancelled — '{gname}': no Steam appid stored")
                NAGOMessageBox.warning(None, "No Steam Game",
                                       "This entry has no Steam appid stored. Edit the game and pick one.")
                return None
            if not (shutil.which("steam") or shutil.which("steam-runtime")
                    or shutil.which("xdg-open")):
                _NAGOLog.session(f"[warn] launch cancelled — '{gname}': steam not on PATH")
                NAGOMessageBox.warning(None, "Steam Not Found",
                                       "Couldn't find the steam command on your PATH. "
                                       "Make sure Steam is installed and accessible.")
                return None
            return notes

        _nwjs_active, _nwjs_fallback = runner_flags(game)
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
        if bool(game.get("use_nwjs")) and not _nwjs_active:
            _nwjs_cfg_path = (load_config().get("nwjs_path", "") or "").strip()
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
                self, buttons=("Open Settings", "Run under Proton"),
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
                _win = self.window()
                if hasattr(_win, "_show_settings"):
                    _win._show_settings("tools")
                return None

        # Runner availability — the same branch selection phase 2 makes:
        # Proton/GOG entries, and native entries carrying a Windows exe (the
        # NW.js fallback), go through umu or System Wine.
        _needs_runner = (not _nwjs_active
                         and (gtype in ("proton", "gog") or _nwjs_fallback))
        if _needs_runner:
            _proton = game.get("proton_path") or self.config.get("default_proton", "")
            if _proton == SYSTEM_WINE_SENTINEL:
                if not shutil.which("wine"):
                    _NAGOLog.session(f"[warn] launch cancelled — '{gname}': System Wine not found")
                    NAGOMessageBox.warning(
                        None, "System Wine Not Found",
                        f"This {_util} is set to launch with System Wine, but no "
                        "'wine' binary was found on PATH.\n\n"
                        "Install Wine via your package manager, or edit this "
                        f"{_util} and pick a Proton build instead.")
                    return None
            elif not find_umu_run():
                _NAGOLog.session(f"[warn] launch cancelled — '{gname}': umu-run not found")
                NAGOMessageBox.warning(
                    None, "umu-launcher Not Found",
                    "umu-launcher is required to launch Proton games but 'umu-run' isn't installed.\n\n"
                    "Install it from Settings → umu-launcher.")
                return None
        return notes

    def _launch_diagnostics(self, plan, started: threading.Event):
        """Keep both filesystem walks off the UI and out of runner startup."""
        from .case_clash import find_clashes, game_root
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
        from .case_clash import log_lines, status_line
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
        from .launch import _log_launch  # late import: launch imports this module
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
                self.status_message.emit(_w)
            # Fold this launch's restore command into the claim made at the
            # Play click. Merged, not assigned: another HDR game that exited
            # during prep may have handed its restore to this claim.
            if prep["hdr_will_fire"]:
                self._hdr_games[gid] = _join_shell(self._hdr_games.get(gid, ""),
                                                   prep["hdr_post_cmd"])
            # comet was started by prep. Tracked now so an abort stops it.
            if prep.get("comet_proc") is not None:
                self._comet_procs[gid] = prep["comet_proc"]

            plan = new_plan(self, game, prep)
            try:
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
                        plan.umu_bin if plan.gtype not in ("native", "steam") else "",
                        plan.env.get("PROTONDB_FIX", "") or plan.env.get("UMU_PROTONFIX", ""),
                        plan.launch_proton,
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
            self._ensure_poll_running()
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
                          lambda: self.game_launched.emit(str(log_path)),
                          lambda: self._set_last_played(gid)):
                try:
                    _step()
                except Exception as _e:
                    _NAGOLog.launch(f"[warn] after start: {_e}")
        except Exception as e:
            self._report_launch_error(game, e, log_path)
        finally:
            # Every exit path: the game is now either tracked or not launching.
            self._launching_games.discard(gid)
            self._launch_clicked.pop(gid, None)
            if not spawned or plan.gtype == "steam":
                self._set_card_running(gid, False)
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
            log_file.write(f"CMD : {' '.join(str(a) for a in plan.cmd)}\n")
            log_file.write(f"CWD : {plan.cwd}\n")
            log_file.write("ENV (overrides / additions vs system environment):\n")
            for k, v in sorted(plan.env.items()):
                if os.environ.get(k) != v:
                    log_file.write(f"  {k}={v}\n")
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
        if plan.gtype == "steam":
            appid = (game.get("exe_path") or "").strip()
            self._steam_watched[appid] = (gid, post_cmd, now)
            self._session_starts[gid] = now
            return
        self._running_games[gid] = (proc, post_cmd, bool(game.get("auto_backup")))
        self._dx_arm(game, proc.pid)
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
        self._set_card_running(gid, True)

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
        except Exception:
            pass
        if plan is not None and plan.tool_dpi_wrapped and plan.dpi_gen is not None:
            threading.Thread(target=_restore_tool_dpi,
                             args=(plan.reg_bin, plan.env, plan.win_exe_path,
                                   plan.pfx, plan.dpi_gen),
                             daemon=True).start()
            _NAGOLog.launch("tool DPI       launch aborted — putting it back")

    def _set_card_running(self, gid: int, on: bool, *, launching: bool = False) -> None:
        card = self._cards.get(gid)
        if card:
            try:
                card.set_running(on, launching=launching)
            except RuntimeError:
                pass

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
        from .launch import _UpscalerLaunchWorker  # late import: launch imports this module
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
        env, gname = plan.env, game["name"]

        def _on_ready(_bin: str, _title: str, _model: str, _gid: int, _log_msg: str):
            if _log_msg:
                _NAGOLog.launch(_log_msg)
            self._upscaler_worker = None
            if not _title:
                return
            # The game may have ended since the window was found; its exit
            # cleanup has run, so an upscaler started now would never stop.
            if _gid not in self._running_games:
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
            except Exception:
                pass
        exe = (game.get("exe_path") or "") if isinstance(game, dict) else ""
        if isinstance(e, FileNotFoundError):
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

    # Longest a post-exit command waits for the auto-backup.
    _POST_EXIT_WAIT_MS = 5 * 60 * 1000

    def _auto_backup_game(self, gid: int, on_finished=None) -> None:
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
        con = None
        game = None
        try:
            con = db_con()
            cur = con.execute("SELECT * FROM games WHERE id=?", (gid,))
            row = cur.fetchone()
            if row:
                cols = [d[0] for d in cur.description]
                game = dict(zip(cols, row))
        except Exception as e:
            _NAGOLog.session(f"[auto-backup] DB read failed for game {gid}: {e}")
            _finished()
            return
        finally:
            if con:
                try: con.close()
                except Exception: pass

        if not game:
            _finished()
            return

        def _set_pill(state: str) -> None:
            if state != "running":
                _finished()
            card = self._cards.get(gid)
            if card:
                try:
                    card.show_backup_pill(state)
                except RuntimeError:
                    pass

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
            mbk = ManualBackupWorker(game, paths)

            def _on_manual_done(result: dict) -> None:
                import datetime as _dt
                fc = result.get("fileCount", 0)
                mb = result.get("totalBytes", 0) / (1024 * 1024)
                stamp = result.get("stamp", _fmt_stamp_short(_dt.datetime.now()))
                summary = f"{fc} file(s) ({mb:.1f} MB) — manual"
                # Write the SAME fields a manual-click backup writes, so the card's
                # "Manual (raw copy)" line and restore routing stay consistent.
                try:
                    con2 = db_con()
                    con2.execute(
                        "UPDATE games SET last_backup=?, backup_summary=?, "
                        "backup_location=? WHERE id=?",
                        (stamp, summary, "manual", gid),
                    )
                    con2.commit()
                    con2.close()
                except Exception as e:
                    _NAGOLog.session(
                        f"[auto-backup] manual DB write failed for game {gid}: {e}"
                    )
                _set_pill("success")
                _NAGOLog.session(
                    f"[auto-backup] manual success  game {gid} '{game.get('name','')}'  "
                    f"files={fc}  size={mb:.2f} MB"
                )
                _cleanup(mbk)

            def _on_manual_failed(msg: str) -> None:
                _set_pill("failed")
                _NAGOLog.session(f"[auto-backup] manual failed game {gid}: {msg}")
                _cleanup(mbk)

            mbk.done.connect(_on_manual_done)
            mbk.failed.connect(_on_manual_failed)
            mbk.finished.connect(mbk.deleteLater)
            mbk.start()
            self._auto_bk_workers.setdefault(gid, []).append(mbk)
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
            try:
                con2 = db_con()
                con2.execute(
                    "UPDATE games SET last_auto_backup=?, auto_backup_summary=? WHERE id=?",
                    (_fmt_stamp_short(_dt.datetime.now()), f"{n} file(s) ({mb:.1f} MB)", gid),
                )
                con2.commit()
                con2.close()
            except Exception as e:
                _NAGOLog.session(f"[auto-backup] DB write failed for game {gid}: {e}")
            _set_pill("success")
            _NAGOLog.session(
                f"[auto-backup] success  game {gid} '{game.get('name','')}'  "
                f"title='{title}'  files={n}  size={mb:.2f} MB  path='{summary.get('root')}'"
                + ("  (ludusavi reported some files FAILED)"
                   if summary.get("anyFailed") else "")
            )

        def _on_failed(msg: str) -> None:
            _set_pill("failed")
            _NAGOLog.session(f"[auto-backup] backup failed game {gid}: {msg}")

        run_job(_engine.backup, game, title, "auto",
                on_done=_on_done, on_failed=_on_failed)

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

    def _stop_comet(self, gid: int, urgent: bool = False):
        """Wind down the comet spawned for this game, if any.

        Does NOT kill on the spot. comet's achievement/statistic upload
        (sync_routine) runs after the game's socket closes, so signalling it
        the instant the game process exits loses everything unlocked since its
        last 10s sync tick. _comet_reap waits for the clean --quit exit first
        and only escalates if that never comes.

        urgent=True shortens every window for the app-quit path, where waiting
        45 seconds is not an option. Still SIGINT-first, so a short sync can
        still complete.

        Safe to call for games that never had a comet.
        """
        proc = self._comet_procs.pop(gid, None)
        if proc is None:
            return
        try:
            if proc.poll() is not None:
                return   # already exited on its own — synced cleanly
            if urgent:
                kwargs = dict(quit_grace=0.5, sigint_grace=3.0, sigterm_grace=1.0)
            else:
                kwargs = {}
            _NAGOLog.session(
                f"[comet] game {gid} exited — waiting for comet (pid {proc.pid}) "
                f"to finish syncing and quit")
            threading.Thread(target=_comet_reap, args=(proc,), kwargs=kwargs,
                             daemon=True).start()
        except Exception as e:
            _NAGOLog.session(f"[warn] [comet] shutdown failed for game {gid}: {e}")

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
        due = {g: w for g, w in self._svc_watch.items()
               if not (w.get("live") and _any_pid_alive(w["live"]))}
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
                if now - w["idle_since"] < _SVC_GRACE_S:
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
        secs = max(0.0, time.monotonic() - start)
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
                card = self._cards.get(gid)
                if row and card:
                    try:
                        card.update_playtime(int(row[0] or 0))
                    except RuntimeError:
                        pass
            else:
                self._session_credited[gid] = mins
        except Exception as e:
            _NAGOLog.session(f"[warn] playtime update failed for game {gid}: {e}")
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass
        return mins

    # ── Launch time log ──────────────────────────────────────────────────────
    def _observe_startup(self, plan, proc, clicked: float, spawned: float) -> None:
        """Observe milestones, without making the game wait for monitoring.

        These are first sightings relative to spawn. A short-lived stage may
        escape sampling, so don't assign its duration to the next stage.
        """
        started = threading.Event()
        if plan.gtype in ("proton", "gog"):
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
                                seen.setdefault("game", now)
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
                    if rc is not None or "game" in seen:
                        break
                    # Back off full /proc walks for long downloads and handoffs.
                    time.sleep(0.25 if time.monotonic() - spawned < 10 else 1.0)
                parts = [f"NAGO {spawned - clicked:.3f}s"]
                parts.extend(f"{label} +{t - spawned:.2f}s" for label, t in seen.items())
                outcome = (f"game process up after {seen['game'] - clicked:.2f}s"
                           if "game" in seen else "game process not seen")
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

    # ── Graphics API hint ────────────────────────────────────────────────────
    def _dx_arm(self, game: dict, root) -> None:
        """Start watching a game that just came up. root: the Popen pid for a
        NAGO launch, the appid (str) for Steam. Windows runtimes only; tools
        are skipped. Every launch is checked — the answer is appended to the
        game's list, so a renderer switch shows up on the next run."""
        try:
            gt = (game.get("game_type") or "").strip().lower()
            if game.get("is_tool") or gt not in ("proton", "gog", "steam"):
                return
            # The entry's exe, as /proc shows a program name (see
            # _dx_scan_maps): Steam entries hold an appid instead.
            _exe = b"" if gt == "steam" else re.split(
                r"[\\/]", (game.get("exe_path") or "").strip())[-1].lower().encode()
            self._dx_watch[game["id"]] = {
                "steam": gt == "steam", "root": root, "exe": _exe,
                "t0": time.monotonic(), "next": 0, "acc": {}, "scans": 0,
                "last": "", "busy": False, "exited": False}
        except Exception as e:
            _NAGOLog.session(f"[warn] dx watch failed for game {game.get('id')}: {e}")

    def _dx_tick(self) -> None:
        """From the poll: start any check that's due, off the UI thread."""
        now = time.monotonic()
        for gid, w in list(self._dx_watch.items()):
            if w["busy"] or w["next"] >= len(_DX_SCAN_AT):
                continue
            if now - w["t0"] < _DX_SCAN_AT[w["next"]]:
                continue
            w["busy"] = True
            last = w["next"] == len(_DX_SCAN_AT) - 1
            w["next"] += 1
            threading.Thread(target=self._dx_scan_worker, args=(gid, w, last),
                             name="nago-dx-scan", daemon=True).start()

    def _dx_scan_worker(self, gid: int, w: dict, last: bool) -> None:
        try:
            pids = (_steam_app_pids(w["root"]) if w["steam"]
                    else _proc_tree_pids(int(w["root"])))
            acc = w["acc"]
            alive = _dx_scan_maps(pids, acc)
            w["scans"] += 1
            # This check's answer, from the processes alive now. It replaces
            # the earlier one when it judged the same program (the game, or
            # the game restarted on a renderer switch) or a bigger process
            # (the game, after an early check caught its launcher). A smaller,
            # different program — the launcher left behind after the game
            # closed — doesn't get to overwrite the game's answer.
            exe = w.get("exe", b"")
            verdict = _dx_verdict(acc, alive, exe) if alive else ""
            if verdict:
                pid = _dx_game_pid(acc, alive, exe)
                pick = (acc.get(("exe", pid), b""), acc.get(("rss", pid), 0))
                prev = w.get("pick")
                # The entry's own exe always wins (an early check may have
                # caught the launcher before the game was up), and once seen,
                # nothing else replaces it — not a bigger launcher left open
                # after the game closed.
                if exe and pick[0] == exe:
                    _take = True
                elif prev is not None and exe and prev[0] == exe:
                    _take = False
                else:
                    _take = prev is None or pick[0] == prev[0] or pick[1] >= prev[1]
                if _take:
                    w["last"], w["pick"] = verdict, pick
        except Exception as e:
            _NAGOLog.session(f"[warn] dx scan failed for game {gid}: {e}")
        finally:
            w["busy"] = False
        # Last check done, or the game exited while this one ran.
        if last or w["exited"]:
            try:
                self._dx_result.emit(gid, w["last"], _DX_RULES)
            except RuntimeError:
                pass        # page gone (app quitting)

    def _dx_finish(self, gid: int) -> None:
        """Game exited: store what the checks so far saw. A game closed before
        the first check stores nothing."""
        w = self._dx_watch.get(gid)
        if w is None:
            return
        w["exited"] = True
        if w["busy"]:
            return          # the running check stores the answer when done
        self._dx_watch.pop(gid, None)
        self._dx_store(gid, w["last"], _DX_RULES)

    def _dx_store(self, gid: int, session: str, key: str) -> None:
        """Append this session's API(s) to the game's list and make them its
        last used. Nothing seen this session: the stored answer stands."""
        self._dx_watch.pop(gid, None)
        now = [k for k in (session or "").split(",") if k]
        if not now:
            return
        con = None
        try:
            con = db_con()
            old = con.execute("SELECT dx_seen, dx_key FROM games WHERE id=?",
                              (gid,)).fetchone()
            was = set()
            # A list built by older rules is started over, not appended to.
            if old and (old[1] or "").split(":")[0] == key:
                was = {k for k in (old[0] or "").split(",") if k}
            # "DirectX 1–7" is the undecided 2D-or-Direct3D answer: once a run
            # with Legacy DirectX settled it, an undecided session keeps that.
            if "dx7" in now and (was & _DX_DDRAW_SETTLED):
                now = [k for k in now if k != "dx7"] + sorted(was & _DX_DDRAW_SETTLED)
            union = was | set(now)
            if union & _DX_DDRAW_SETTLED:
                union.discard("dx7")
            if union & {"gl", "vk"}:
                union.discard("glvk")       # another run settled it
            seen = ",".join(k for k, _n in _DX_APIS if k in union)
            last = ",".join(k for k, _n in _DX_APIS if k in now)
            con.execute("UPDATE games SET dx_seen=?, dx_last=?, dx_key=? WHERE id=?",
                        (seen, last, key, gid))
            con.commit()
        except Exception as e:
            _NAGOLog.session(f"[warn] dx hint save failed for game {gid}: {e}")
            return
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass
        self._dx_cache_set(gid, seen, last, key)
        _names = dict(_DX_APIS)
        _NAGOLog.session(f"[dx] game {gid}: this run "
                         + ", ".join(_names[k] for k in last.split(",") if k in _names)
                         + " · seen " + ", ".join(_names[k] for k in seen.split(",") if k in _names))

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
          • _running_games  — native/proton games tracked via Popen.poll()
          • _steam_watched  — Steam games tracked via registry.vdf RunningAppID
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
                    if proc.poll() is not None:
                        # Capture returncode here while proc is still in hand —
                        # gid is popped below, so re-fetching it later is too late.
                        exited.append((gid, post_cmd, do_auto_bk, proc.returncode))
                except Exception:
                    exited.append((gid, post_cmd, do_auto_bk, None))
            for gid, post_cmd, do_auto_bk, _exit_code in exited:
                self._running_games.pop(gid, None)
                self._finish_game(gid, post_cmd, do_auto_bk, _exit_code)

        # ── Steam: /proc-based tracking ───────────────────────────────────
        if not self._steam_watched:
            # Nothing tracked on either path — park the timer until the next
            # launch (_ensure_poll_running restarts it).
            if not self._running_games:
                self._poll_timer.stop()
            return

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
            card = self._cards.get(gid)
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
                    _g = next((g for g in self._all_games if g.get("id") == gid), None)
                    if _g is not None:
                        self._dx_arm(_g, appid)
                self._steam_seen.add(appid)
                if card:
                    try:
                        card.set_running(True)
                    except RuntimeError:
                        pass
            else:
                was_running = (appid in self._steam_seen) or (card.is_running if card else False)
                if was_running:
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
                    # ── Steam exit: sync authoritative playtime (background) ─
                    _key = self.config.get("steam_api_key", "")
                    if _key:
                        _w = SteamPlaytimeWorker(_key)
                        def _on_exit_pt(bulk, _gid=gid, _appid=appid):
                            fresh = bulk.get(_appid, 0)
                            if fresh <= 0:
                                return
                            con = None
                            try:
                                con = db_con()
                                row = con.execute(
                                    "SELECT playtime_minutes FROM games WHERE id=?",
                                    (_gid,)
                                ).fetchone()
                                prev = int(row[0]) if row and row[0] else 0
                                if fresh > prev:
                                    con.execute(
                                        "UPDATE games SET playtime_minutes=? WHERE id=?",
                                        (fresh, _gid)
                                    )
                                    con.commit()
                                    _card = self._cards.get(_gid)
                                    if _card:
                                        try:
                                            _card.update_playtime(fresh)
                                        except RuntimeError:
                                            pass
                            except Exception as e:
                                _NAGOLog.session(f"[warn] Steam playtime update failed for game {_gid}: {e}")
                            finally:
                                if con is not None:
                                    try:
                                        con.close()
                                    except Exception:
                                        pass
                        _w.done.connect(_on_exit_pt)
                        # Keep a strong ref until the thread finishes — a bare local
                        # gets GC'd mid-run and Qt aborts ("Destroyed while thread is
                        # still running"). Same pattern as _single_cover_workers.
                        _w.finished.connect(lambda w=_w: self._steam_exit_workers.discard(w))
                        _w.finished.connect(_w.deleteLater)
                        self._steam_exit_workers.add(_w)
                        _w.start()
                    # ─────────────────────────────────────────────────────────
                    if card:
                        try:
                            card.set_running(False)
                        except RuntimeError:
                            pass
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

        # Last tracked game exited (or timed out) this tick — park the timer.
        if not self._running_games and not self._steam_watched:
            self._poll_timer.stop()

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
            had_session = gid in self._session_starts
            mins = self._flush_playtime(gid, final=True)
            _NAGOLog.launch("-" * 64)
            _NAGOLog.launch(f"EXIT  game_id={gid}")
            hint = self._EXIT_HINTS.get(exit_code, " (non-zero)") if exit_code else ""
            _NAGOLog.launch(f"Exit code      {exit_code if exit_code is not None else '(unknown)'}{hint}")
            if had_session:
                _NAGOLog.launch(f"Session time   {mins} min")
            threading.Thread(target=self._log_resolved_proton, args=(gid,),
                             name="nago-exit-proton", daemon=True).start()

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
                    gid, on_finished=(lambda c=post_cmd: self._run_post_exit(c)) if post_cmd else None)
            elif post_cmd:
                self._run_post_exit(post_cmd)

        step("upscaler", stop_upscaler)
        step("card", lambda: self._set_card_running(gid, False))
        step("exit signal", lambda: self.game_exited.emit(gid))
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
            _NAGOLog.launch(f"Post-exit cmd  started: {post_cmd}")
        except Exception as e:
            self.status_message.emit(f"Post-exit command failed: {e}")
            _NAGOLog.launch(f"[error] Post-exit command failed: {e}  cmd={post_cmd}")

    def _log_resolved_proton(self, gid: int) -> None:
        """Thread: log the Proton build umu actually ran, read back from the
        game's log (umu prints it at startup) — the only place it's known for
        the auto choices. Off the UI thread: the log can be large."""
        from .launch import _find_proton_install_dir, _resolve_proton_from_umu_log  # late import: launch imports this module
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
                pp = (row[2] or self.config.get("default_proton", "") or "").strip()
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

    def _game_log_path(self, game: dict) -> Path:
        """Compute the per-game log file path."""
        return NAGO_HOME / "logs" / f"{slugify(game['name'])}_{game['id']}.log"

    @staticmethod
    def _parse_launch_args(raw: str) -> list[str]:
        """Split a launch-arguments string into argv tokens.
        Uses shell-style splitting so quotes work: `-foo "bar baz"` → ['-foo', 'bar baz'].
        Returns [] for empty/None input. Falls back to whitespace split if shlex chokes
        (e.g. on unbalanced quotes in user input)."""
        s = (raw or "").strip()
        if not s:
            return []
        try:
            return shlex.split(s)
        except ValueError:
            return s.split()

    @staticmethod
    def _parse_env_vars(raw: str) -> dict:
        """Parse a string of `KEY=VALUE` pairs separated by whitespace into a dict.
        Uses shell-style splitting so values with spaces work when quoted:
        `FOO=bar BAZ="hello world"` → {'FOO': 'bar', 'BAZ': 'hello world'}.
        Tokens without '=' are skipped silently."""
        s = (raw or "").strip()
        if not s:
            return {}
        try:
            tokens = shlex.split(s)
        except ValueError:
            tokens = s.split()
        out: dict[str, str] = {}
        for tok in tokens:
            if "=" not in tok:
                continue
            key, _, value = tok.partition("=")
            key = key.strip()
            if key:
                out[key] = value
        return out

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

    def _show_game_log(self, game: dict):
        """Open the most recent log file for a game in the system default editor."""
        log_path = self._game_log_path(game)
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
        # Always re-read cover_path from DB so the dialog shows the current cover
        con = db_con()
        row = con.execute("SELECT cover_path, hero_path, banner_zoom, banner_pos, banner_pos_x, "
                          "dx_seen, dx_key, dx_last FROM games WHERE id=?", (game["id"],)).fetchone()
        con.close()
        if row:
            game["dx_seen"], game["dx_key"], game["dx_last"] = row[5] or "", row[6] or "", row[7] or ""
            game["cover_path"]  = row[0] or ""
            game["hero_path"]   = row[1] or ""
            game["banner_zoom"] = row[2] if row[2] is not None else 1.0
            game["banner_pos"]  = row[3] if row[3] is not None else 50.0
            game["banner_pos_x"] = row[4] if row[4] is not None else 50.0
        # Save-backup fields change behind the card's back (the Save backups
        # tab writes them directly, History restore sets backup_key).
        fresh = self._entry_row(game["id"]) or {}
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
            con = db_con()
            con.execute("""
                UPDATE games SET name=?, exe_path=?, game_type=?, proton_path=?,
                                 umu_enabled=?, umu_gameid=?, umu_store=?,
                                 launch_args=?, env_vars=?, vn_jp_locale=?,
                                 use_wined3d=?, use_wow64=?, use_wayland=?,
                                 no_esync=?, no_fsync=?, no_ntsync=?,
                                 legacy_mediaconv=?, video_decode_mode=?,
                                 pre_launch_cmd=?, post_exit_cmd=?,
                                 auto_backup=?, use_ludusavi=?,
                                 gamescope_enabled=?,
                                 upscale_enabled=?, upscale_model=?, upscale_crop=?,
                                 hdr_enabled=?, hdr_monitor=?, gog_id=?,
                                 fsr4_upgrade=?, optiscaler_dll=?, fsr4_indicator=?,
                                 mangohud_enabled=?, fps_limit=?, rating=?, store_url=?,
                                 install_dir=?,
                                 is_tool=?, tool_dpi=?, use_comet=?,
                                 steam_opts=?, use_nwjs=?
                WHERE id=?
            """, (d["name"], d["exe_path"], d["game_type"], d["proton_path"],
                  d["umu_enabled"], d["umu_gameid"], d["umu_store"],
                  d["launch_args"], d["env_vars"], d.get("vn_jp_locale", 0),
                  d.get("use_wined3d", 0), d.get("use_wow64", 0), d.get("use_wayland", 0),
                  d.get("no_esync", 0), d.get("no_fsync", 0), d.get("no_ntsync", 0),
                  d.get("legacy_mediaconv", 0), d.get("video_decode_mode", "default"),
                  d["pre_launch_cmd"], d["post_exit_cmd"],
                  d.get("auto_backup", 0),
                  d.get("use_ludusavi", 1),
                  d.get("gamescope_enabled", 0),
                  d.get("upscale_enabled", 0), d.get("upscale_model", "fast"),
                  d.get("upscale_crop", ""),
                  d.get("hdr_enabled", 0), d.get("hdr_monitor", ""), d.get("gog_id", ""),
                  d.get("fsr4_upgrade", ""), d.get("optiscaler_dll", ""), d.get("fsr4_indicator", 0),
                  d.get("mangohud_enabled", 0), d.get("fps_limit", 0), d.get("rating", 0), d.get("store_url", ""),
                  d.get("install_dir", ""),
                  d.get("is_tool", 0), d.get("tool_dpi", 0), d.get("use_comet", 0),
                  d.get("steam_opts", ""), d.get("use_nwjs", 0),
                  game["id"]))
            con.execute("UPDATE games SET legacy_dx=? WHERE id=?",
                        (d.get("legacy_dx", 0), game["id"]))
            con.commit()
            con.close()
            # Wine Prefix dropdown (Edit Tool only). Two cases:
            #   - an explicit choice (existing row or Browse for Prefix) →
            #     pin it directly, prefix_owned=0. Repointing is a silent
            #     detach — nothing on disk is touched, matches Edit's other
            #     "just overwrite the pointer" fields.
            #   - dropdown back on "New Prefix" AND this tool previously
            #     referenced something else (prefix_owned was 0) → the user
            #     is reversing a share; give it back a fresh canonical prefix
            #     of its own. If it was already owned (never shared), this
            #     is a no-op — don't touch a perfectly good existing pin.
            if d.get("is_tool"):
                _prefix_choice = (d.get("_prefix_dropdown_choice") or "").strip()
                if _prefix_choice:
                    try:
                        _pcon = db_con()
                        _pcon.execute(
                            "UPDATE games SET prefix_path=?, prefix_owned=0 WHERE id=?",
                            (_prefix_choice, game["id"]))
                        _pcon.commit()
                        _pcon.close()
                        _NAGOLog.session(
                            f"[edit-game] tool '{d['name']}' now shares prefix: {_prefix_choice}")
                    except Exception as _pe:
                        _NAGOLog.session(f"[warn] _edit_game: failed to pin shared prefix_path: {_pe}")
                else:
                    _prev_owned = (bool(int(game.get("prefix_owned", 1) or 0))
                                   if game.get("prefix_owned") is not None else True)
                    if not _prev_owned:
                        try:
                            _fresh_pfx = str(derive_prefix_path(d["name"], game["id"]))
                            _pcon = db_con()
                            _pcon.execute(
                                "UPDATE games SET prefix_path=?, prefix_owned=1 WHERE id=?",
                                (_fresh_pfx, game["id"]))
                            _pcon.commit()
                            _pcon.close()
                            _NAGOLog.session(
                                f"[edit-game] tool '{d['name']}' reverted to its own prefix: {_fresh_pfx}")
                        except Exception as _pe:
                            _NAGOLog.session(f"[warn] _edit_game: failed to revert to owned prefix: {_pe}")
            # Manually edited playtime — separate targeted write, only when
            # the dialog staged one (key absent otherwise, see result_data).
            if "playtime_minutes" in d:
                _ptcon = db_con()
                try:
                    _ptcon.execute("UPDATE games SET playtime_minutes=? WHERE id=?",
                                   (int(d["playtime_minutes"]), game["id"]))
                    _ptcon.commit()
                finally:
                    _ptcon.close()
                _NAGOLog.session(
                    f'[edit-game] "{d["name"]}" playtime manually set to '
                    f'{int(d["playtime_minutes"])} min'
                )
            # Update the card in-place — no full rebuild, no flash.
            card = self._cards.get(game["id"])
            if card:
                card.update_game_data(d)
                if "playtime_minutes" in d:
                    card.update_playtime(int(d["playtime_minutes"]))
            # Refresh cover if it changed — re-read from DB to get the committed path
            con2 = db_con()
            try:
                cover_row = con2.execute("SELECT cover_path FROM games WHERE id=?",
                                         (game["id"],)).fetchone()
            finally:
                con2.close()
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
        card = GameCard(game, accent_color=self.config.get("accent_color", DEFAULT_ACCENT))
        card.launch_requested.connect(self._launch_game)
        card.edit_requested.connect(self._edit_game)
        card.delete_requested.connect(self._delete_game)
        card.history_requested.connect(self._move_to_history)
        card.cover_requested.connect(self.pick_cover)
        card.categories_requested.connect(self._assign_categories)
        card.show_log_requested.connect(self._show_game_log)
        card.delete_prefix_requested.connect(self._delete_prefix)
        card.force_terminate_requested.connect(self._force_terminate_game)
        card.kill_prefix_procs_requested.connect(self._kill_prefix_processes)
        card.run_in_prefix_requested.connect(self._run_file_in_prefix)
        card.stop_prefix_run_requested.connect(self._stop_prefix_run)
        card.hide_requested.connect(self._toggle_hide_game)
        return card

    def _entry_row(self, gid: int) -> "dict | None":
        try:
            con = db_con()
            cur = con.execute("SELECT * FROM games WHERE id=?", (gid,))
            r = cur.fetchone()
            cols = [d[0] for d in cur.description]
            con.close()
            return dict(zip(cols, r)) if r else None
        except Exception as e:
            _NAGOLog.session(f"[warn] _entry_row({gid}): {e}")
            return None

    def _refuse_if_running(self, gid: int, verb: str) -> bool:
        if (gid in self._running_games or gid in self._launching_games
                or any(e[0] == gid for e in self._steam_watched.values())):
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
        self._running_games.pop(gid, None)
        self._dx_watch.pop(gid, None)
        self._stop_comet(gid)
        _dpi_info = self._tool_dpi_restore.pop(gid, None)
        if _dpi_info:
            threading.Thread(target=_restore_tool_dpi,
                             args=_dpi_info, daemon=True).start()
        for appid in [a for a, e in self._steam_watched.items() if e[0] == gid]:
            self._steam_watched.pop(appid, None)
        self._all_games = [g for g in self._all_games if g["id"] != gid]
        self._game_cats.pop(gid, None)
        card = self._cards.pop(gid, None)
        if card:
            card.hide()
            card.setParent(None)
            card.deleteLater()
        self._apply_filter(self._current_filter_text, self._current_category_id)
        self.prefixes_changed.emit()
        self._notify_running()

    def _on_wipes_done(self, attempted: list, left: list):
        _set_pending_wipes([p for p in _pending_wipes()
                            if p not in attempted or p in left])

    def _wipe_in_background(self, name: str, heavy: list, prefix: "Path | None",
                            install: "Path | None", install_trash: bool,
                            game: dict, after=None) -> None:
        """Delete the big leftovers off the UI thread. `heavy` are NAGO-made
        folders (_wipe_paths); `install` is the game folder, re-vetted by
        _install_delete_target just before it goes."""
        pend = [str(p) for p in heavy]
        if pend:
            _set_pending_wipes(_pending_wipes() + pend)

        def _work():
            notes = []
            if prefix is not None:
                try:
                    _kill_wineprefix_processes(str(prefix))
                except Exception:
                    pass
            # Game folder first: when it lives inside the prefix, the prefix
            # wipe below would otherwise take it permanently instead of to
            # the Trash.
            if install is not None:
                tgt, why = _install_delete_target(game)
                if tgt is None or str(tgt) != str(install):
                    notes.append(f"game folder kept ({why or 'changed since'})")
                    _NAGOLog.session(f"[remove] game folder refused at delete time: {install} — {why}")
                elif install_trash:
                    if _move_to_trash(tgt):
                        notes.append("game folder moved to Trash")
                        _NAGOLog.session(f"[remove] trashed game folder {tgt}")
                    else:
                        notes.append("game folder couldn't go to Trash — left in place")
                else:
                    if _rmtree_checked(tgt):
                        notes.append("game folder deleted")
                        _NAGOLog.session(f"[remove] deleted game folder {tgt}")
                    else:
                        notes.append("game folder couldn't be deleted")
            left = _wipe_paths(pend)
            if left:
                notes.append("some files couldn't be deleted (see the session log)")
            try:
                self._wipes_done.emit(pend, left)
            except RuntimeError:
                pass
            if after is not None:
                after(notes)
            elif notes:
                try:
                    self.status_message.emit(f"Removed {name} — " + "; ".join(notes))
                except RuntimeError:
                    pass
            try:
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
        dlg = RemoveEntryDialog(game, bool(self._is_tool), self)
        dlg.exec()
        if not dlg._accepted:
            return
        ch = dlg.choice()
        name = game.get("name") or ""
        prefix = Path(ch["prefix"][0]) if ch.get("prefix") else None
        heavy = []
        for k in ("prefix", "shader", "comet", "backups"):
            heavy += [Path(p) for p in ch.get(k, [])]
        install = Path(ch["install"][0]) if ch.get("install") else None
        self._drop_entry(game)
        self.status_message.emit(f"Removed {name}")
        _NAGOLog.session(f"[remove] {name} (id {gid}): " +
                         (", ".join(k for k in ch if k != "install_trash") or "entry only"))
        if heavy or install:
            self._wipe_in_background(name, heavy, prefix, install,
                                     bool(ch.get("install_trash")), game)

    def _move_to_history(self, gid: int):
        """Game → History: keep the shell (name, playtime, paths, store id,
        launch args, env vars), back up its saves, wipe everything else —
        prefix included. Steam's own prefix and the game folder are never
        touched."""
        if self._is_tool or self._refuse_if_running(gid, "move"):
            return
        game = self._entry_row(gid)
        if not game:
            return
        import html
        name = game.get("name") or ""
        others = _db_rows(exclude_id=gid)
        prefix = _prefix_wipe_target(game)
        # The game installed inside its own prefix: wiping it would delete the
        # game, which Move to History never does. The prefix stays.
        pfx_has_game = _install_inside(game, prefix)
        if pfx_has_game:
            _NAGOLog.session(f"[history] {name}: installed inside its prefix — prefix kept: {prefix}")
            prefix = None
        # Ask only when something can't come back: the Wine prefix (saves the
        # backup might miss). Everything else either rebuilds itself or is a
        # minute to redo after Restore, so a Steam or native game just goes.
        if prefix is not None:
            box = NAGOMessageBox(
                "question", "Move to History",
                f"Move <b>{html.escape(name)}</b> to History?<br><br>"
                f"NAGO keeps its name, playtime and paths, backs up its saves, and "
                f"wipes everything else, including its Wine prefix.",
                parent=self, buttons=("Cancel", "Move"), default_button="Cancel")
            box.exec()
            if box.result_label() != "Move":
                return
        heavy = [p for p in (prefix, _shader_cache_target(game)) if p]
        heavy += _comet_gameplay_dirs(game, others)
        try:
            hid = history_add(game)
        except Exception as e:
            _NAGOLog.session(f"[history] couldn't write the shell for {name}: {e}")
            NAGOMessageBox.critical(self, "Move to History",
                                    f"Couldn't save {name} to History, so nothing was changed.\n\n{e}")
            return
        if history_keep_icon(game, hid):
            game = dict(game, icon_path="")      # History's now — the wipe must not see it
        self._drop_entry(game)
        self.status_message.emit(f"Moved {name} to History — backing up saves…")
        self.history_changed.emit()
        _NAGOLog.session(f"[history] moved {name} (id {gid}) → history row {hid}")

        def _after_backup(result: str):
            dirs = [str(p) for p in _game_backup_dirs(game, others)]
            try:
                con = db_con()
                con.execute("UPDATE history SET backups=? WHERE id=?",
                            (json.dumps(dirs), hid))
                con.commit()
                con.close()
            except Exception as e:
                _NAGOLog.session(f"[history] backups column for {hid}: {e}")
            self.history_changed.emit()
            keep_prefix = result == "failed" and prefix is not None
            todo = [p for p in heavy if not (keep_prefix and p == prefix)]
            msg = {"ok": "saves backed up", "none": "no saves to back up",
                   "failed": "save backup failed" +
                             (" — prefix kept" if keep_prefix else "")}[result]
            if pfx_has_game and result != "failed":
                msg += " — prefix kept (the game is installed inside it)"
            if keep_prefix:
                _NAGOLog.session(f"[history] backup failed for {name}; kept prefix {prefix}")

            def _done(notes, msg=msg):
                try:
                    self.status_message.emit(f"Moved {name} to History — {msg}")
                except RuntimeError:
                    pass
            if todo:
                self._wipe_in_background(name, todo, None if keep_prefix else prefix,
                                         None, False, game, after=_done)
            else:
                _done([])

        self._history_backup(game, _after_backup)

    def _history_backup(self, game: dict, on_done) -> None:
        """Back up a game's saves before it moves to History: ludusavi when it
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
            paths = [p for p in paths if os.path.exists(os.path.expanduser(p))]
            if not paths:
                return False
            w = ManualBackupWorker(game, paths)
            w.done.connect(lambda r: on_done("ok" if r.get("fileCount", 0) else "none"))
            w.failed.connect(lambda m: (_NAGOLog.session(f"[history] manual backup failed for {name}: {m}"),
                                        on_done("failed")))
            _keep(w)
            w.start()
            return True

        def _nothing(why: str):
            _NAGOLog.session(f"[history] {name}: {why}")
            if not _manual():
                on_done("none")

        if not int(game.get("use_ludusavi", 1) or 0) or not _engine.available():
            _nothing("custom save paths mode, or ludusavi not installed")
            return

        def _job(game=game):
            # The stored match, confirmed or not: the prefix is about to go,
            # so a likely guess beats no backup. No match yet → find one now.
            title = (game.get("ludusavi_title") or "").strip()
            if not title:
                m = _engine.match(game)
                if not m.title or not m.files:
                    return {"fileCount": 0, "title": m.title}
                title = m.title
            return _engine.backup(game, title, "manual")

        def _done(r: dict):
            n = int(r.get("fileCount", 0) or 0)
            if n < 1:
                _nothing(f"ludusavi found no files ({r.get('title') or 'no match'})")
                return
            _NAGOLog.session(f"[history] backed up {name} via ludusavi as "
                             f"'{r.get('title')}' ({n} files)")
            on_done("ok")

        def _failed(msg: str):
            # Ludusavi knows something here but couldn't back it up: the
            # stored save paths, or count it as failed so the prefix is kept.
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

    def _prefix_peers_running(self, pfx: str, exclude_gid: int) -> list[str]:
        """Names of OTHER currently-running entries whose prefix is the same
        folder as `pfx`. Checks this page AND its sibling grid, because Library
        and Tools are separate LibraryPage instances with separate
        _running_games dicts — a tool sharing a game's prefix lives in the other
        one. Compares RESOLVED paths so a symlinked or trailing-slash variant
        still matches. Never raises; on error it returns what it has, and an
        empty list simply means 'sweep is safe'."""
        try:
            target = _norm_prefix_path(pfx)   # also folds a trailing 'pfx'
        except Exception:
            return []
        pages = [self]
        sib = getattr(self, "_sibling_page", None)
        if sib is not None:
            pages.append(sib)
        names: list[str] = []
        for page in pages:
            try:
                running = list(getattr(page, "_running_games", {}).keys())
                rows = getattr(page, "_all_games", [])
            except Exception:
                continue
            for rgid in running:
                if rgid == exclude_gid:
                    continue
                row = next((g for g in rows if g.get("id") == rgid), None)
                if row is None:
                    continue
                if (row.get("game_type") or "") not in ("proton", "gog"):
                    continue
                try:
                    rp = _norm_prefix_path(resolve_prefix(row, persist=False))
                except Exception:
                    continue
                if rp == target:
                    nm = row.get("name") or "(unnamed)"
                    if nm not in names:
                        names.append(nm)
        return names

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
            if not val or val in (UMU_DEFAULT_SENTINEL, "GE-Proton", SYSTEM_WINE_SENTINEL):
                return val
            try:
                p = Path(val).resolve()
                if p.is_file() and p.name == "proton":
                    return str(p.parent)
                if p.is_dir():
                    return str(p)
            except Exception:
                pass
            return val

        mine = _norm(this_runner)
        try:
            target = _norm_prefix_path(pfx)   # also folds a trailing 'pfx'
        except Exception:
            return []
        pages = [self]
        sib = getattr(self, "_sibling_page", None)
        if sib is not None:
            pages.append(sib)
        out: list[str] = []
        for page in pages:
            try:
                running = list(getattr(page, "_running_games", {}).keys())
                rows = getattr(page, "_all_games", [])
            except Exception:
                continue
            for rgid in running:
                if rgid == exclude_gid:
                    continue
                row = next((g for g in rows if g.get("id") == rgid), None)
                if row is None:
                    continue
                if (row.get("game_type") or "") not in ("proton", "gog"):
                    continue
                try:
                    rp = _norm_prefix_path(resolve_prefix(row, persist=False))
                except Exception:
                    continue
                if rp != target:
                    continue
                if _norm(row.get("proton_path") or "") != mine:
                    nm = row.get("name") or "(unnamed)"
                    if nm not in out:
                        out.append(nm)
        return out

    def _force_terminate_game(self, game: dict):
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
                parent=self, buttons=("Cancel launch", "Keep launching"),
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
            self._set_card_running(gid, False)
            restore = self._release_hdr(gid, "launch cancelled")
            if restore:
                self._run_hdr_restore(restore, "launch cancelled — back to SDR")
            _NAGOLog.session(f"[force-terminate] {gname}: launch cancelled during prep")
            self.status_message.emit(f"Launch cancelled: {gname}")
            return

        # Resolve the prefix id-anchored, exactly like _delete_prefix does.
        # Previously this used a bespoke `stored if Path(stored).exists() else
        # get_game_prefix(...)` fallback, which had two faults: get_game_prefix
        # mkdir()s the folder (a force-KILL must never create a prefix), and a
        # stored path that isn't currently on disk — e.g. a prefix on an
        # unmounted drive — silently fell through to the DERIVED path, so the
        # sweep targeted the wrong prefix entirely.
        pfx = ""
        peers: list[str] = []
        if gtype in ("proton", "gog"):
            pfx = str(resolve_prefix(game, persist=False))
            peers = self._prefix_peers_running(pfx, gid)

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
            parent=self,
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
                self.status_message.emit(f"Force-terminated {gname}")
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
            except Exception:
                pass

        # Tool DPI restore is claimed here rather than left to the exit poll.
        # The poll would fire it ~0-2s from now, i.e. WHILE the prefix sweep
        # below is still running — and the restore's own `umu-run reg delete`
        # carries WINEPREFIX=<pfx> in its environ, so the sweep would SIGKILL
        # the very process doing the restore and the DPI override would stay
        # applied. Claiming it now and chaining it AFTER the sweep removes the
        # race. Popping also stops the poll from double-firing it.
        _dpi_info = self._tool_dpi_restore.pop(gid, None)

        if gtype in ("proton", "gog"):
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
            except Exception:
                pass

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
        except Exception:
            pass
        try:
            if ((prep or {}).get("hdr_will_fire") and prep.get("hdr_post_cmd")
                    and not self._hdr_games):
                self._run_hdr_restore(prep["hdr_post_cmd"],
                                      "cancelled launch — back to SDR")
        except Exception as e:
            _NAGOLog.session(f"[warn] cancelled-prep cleanup failed: {e}")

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
        pfx = str(resolve_prefix(game, persist=False))
        peers = self._prefix_peers_running(pfx, gid)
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
        """Delete the WINEPREFIX for a game or tool after confirmation.

        Games: unchanged behaviour — a game always owns and deletes its own
        prefix directly.

        Tools: never hard-blocked, but the warning always names who actually
        owns the prefix about to be removed, since a tool's prefix may be a
        reference to another Tool's or Game's prefix (see the Wine Prefix
        dropdown in Add/Edit Tool). That correctly-named warning is the
        safety mechanism — there's no separate backup step.

        Deletion itself always goes through the desktop's real trash (gio),
        not a hard rmtree — restorable like any other delete, for games and
        tools alike.
        """
        gid   = game["id"]
        gname = game.get("name", "Game")
        is_tool = bool(game.get("is_tool"))
        # Resolve the exact prefix this row uses — id-anchored, never a
        # slug-prefix guess, so a sibling's prefix can't be targeted.
        pfx = resolve_prefix(game, persist=False)
        pfx_str = str(pfx)

        # Never delete a prefix something is still running in.
        _busy = []
        if gid in self._running_games or gid in self._launching_games:
            _busy.append(gname)
        try:
            _busy += [n for n in self._prefix_peers_running(pfx_str, gid) if n not in _busy]
        except Exception:
            pass
        try:
            _left = 0 if _busy else _count_wineprefix_processes(pfx_str)
        except Exception:
            _left = 0
        if _busy or _left > 0:
            _why = (f"<b>{', '.join(_busy)}</b> {'is' if len(_busy) == 1 else 'are'} "
                    f"still running in it. Close {'it' if len(_busy) == 1 else 'them'} first."
                    if _busy else
                    f"{_left} Wine process(es) are still running in it. Use "
                    f"<b>Kill Prefix Processes</b> first.")
            NAGOMessageBox(
                "warning", "Prefix In Use",
                f"Can't delete this prefix yet — {_why}<br><br><code>{pfx_str}</code>",
                parent=self).exec()
            return

        if not is_tool:
            # A Utility may be set to use this game's prefix — name it.
            _sharers = find_prefix_references(pfx_str, exclude_id=gid)
            _share_note = ""
            if _sharers:
                _sn = ", ".join(r.get("name", "another entry") for r in _sharers[:3])
                if len(_sharers) > 3:
                    _sn += f", and {len(_sharers) - 3} more"
                _share_note = (f"This prefix is also used by <b>{_sn}</b> — "
                               f"deleting it removes their files too.<br><br>")
            warn_html = (
                f"Delete the Wine prefix for <b>{gname}</b>?<br><br>"
                f"This removes all Wine configuration, "
                f"installed runtime files, and any "
                f"<span style='color:#ef4444;font-weight:600;'>save files</span> "
                f"stored inside the prefix.<br><br>"
                f"{_share_note}"
                f"<code>{pfx_str}</code><br><br>"
                f"The folder goes to your trash when the system allows it; otherwise it is deleted for good."
            )
        else:
            owned = bool(int(game.get("prefix_owned", 1) or 0)) if game.get("prefix_owned") is not None else True
            if not owned:
                # This tool is a reference — find who it actually points at.
                # One message regardless of whether the owner is a Game or
                # another Tool: naming it correctly is what matters.
                owners = find_prefix_references(pfx_str, exclude_id=gid)
                owner = owners[0] if owners else None
                if owner is None:
                    warn_html = (
                        f"Delete the Wine prefix used by <b>{gname}</b>?<br><br>"
                        f"This prefix isn't tracked as belonging to any other {UTIL_NOUN} "
                        f"or Game in NAGO — deleting it removes it "
                        f"<span style='color:#ef4444;font-weight:600;'>entirely</span>."
                        f"<br><br><code>{pfx_str}</code><br><br>"
                        f"The folder goes to your trash when the system allows it; otherwise it is deleted for good."
                    )
                else:
                    warn_html = (
                        f"<b>{gname}</b> doesn't have its own prefix — it uses "
                        f"<b>{owner.get('name','another entry')}</b>'s prefix.<br><br>"
                        f"Deleting it will delete "
                        f"<b>{owner.get('name','that entry')}</b>'s prefix too, "
                        f"including any files or "
                        f"<span style='color:#ef4444;font-weight:600;'>saves</span> "
                        f"stored there."
                        f"<br><br><code>{pfx_str}</code><br><br>"
                        f"The folder goes to your trash when the system allows it; otherwise it is deleted for good."
                    )
            else:
                # Owned by this tool — but another row may still be pointing
                # at it (a Tool-chain: Tool B configured to use Tool A's
                # prefix). Games can never reference a Tool's prefix, so any
                # referencer found here is necessarily another Tool.
                referencers = find_prefix_references(pfx_str, exclude_id=gid)
                if referencers:
                    names = ", ".join(r.get("name", f"another {UTIL_NOUN}") for r in referencers[:3])
                    if len(referencers) > 3:
                        names += f", and {len(referencers) - 3} more"
                    warn_html = (
                        f"Delete the Wine prefix for <b>{gname}</b>?<br><br>"
                        f"This prefix is also used by <b>{names}</b> — deleting it "
                        f"removes their shared files too."
                        f"<br><br><code>{pfx_str}</code><br><br>"
                        f"The folder goes to your trash when the system allows it; otherwise it is deleted for good."
                    )
                else:
                    warn_html = (
                        f"Delete the Wine prefix for <b>{gname}</b>?<br><br>"
                        f"This will permanently remove all Wine configuration and "
                        f"installed runtime files inside the prefix."
                        f"<br><br><code>{pfx_str}</code><br><br>"
                        f"The folder goes to your trash when the system allows it; otherwise it is deleted for good."
                    )

        # Delete is also the reset: umu / Wine build a new prefix on first run.
        warn_html += "<br><br>Nago creates a fresh prefix the next time you play."
        box = NAGOMessageBox(
            "warning", "Delete Prefix", warn_html,
            parent=self, buttons=("Delete", "Cancel"), default_button="Cancel",
        )
        box.exec()
        if box.result_label() != "Delete":
            return

        try:
            _how = _trash_or_delete_path(pfx)
            if _how == "failed":
                raise RuntimeError("neither trash nor hard-delete succeeded")
            self.status_message.emit(f"Prefix deleted: {gname}")
            self.prefixes_changed.emit()
        except Exception as e:
            NAGOMessageBox(
                "critical", "Delete Failed",
                f"Could not delete prefix:<br><code>{e}</code>",
                parent=self,
            ).exec()

    def _run_file_in_prefix(self, game: dict):
        """Right-click 'Run File in Prefix' — same engine as the Edit Game
        dialog's button (_RunInPrefixWorker, shared at module scope), just
        triggered straight from the card instead of requiring the dialog
        to be open first.

        Prefix resolution goes through prepare_prefix_for_run(), i.e.
        resolve_prefix() — the same as the game launch and the dialog
        button. The old "stored path if it exists, else get_game_prefix()"
        lookup built a second prefix whenever the pinned one hadn't been
        created yet (a rename before first launch, a legacy folder, an
        unmounted drive), and this docstring wrongly claimed the context
        menu had already corrected the path — it resolves with
        persist=False and corrects nothing.

        Proton/env come from the saved DB values (game.get("proton_path"),
        game.get("env_vars")) since there's no open dialog to read a live
        unsaved selection from — same pattern the main launch path uses.
        """
        gid   = game["id"]
        gname = game.get("name", "Game")

        if gid in self._prefix_run_workers:
            # Already running — menu would have shown Stop instead, but
            # guard anyway in case of a stale click.
            return

        # Runner first: umu for Proton, system wine for System Wine entries.
        _runner = _resolve_prefix_run_runner(resolve_proton_value(
            game.get("proton_path") or self.config.get("default_proton", ""),
            self.config)[0])
        if _runner["error"]:
            NAGOMessageBox.warning(self, _runner["error_title"], _runner["error"])
            return
        umu_bin = _runner["bin"]

        downloads = Path.home() / "Downloads"
        fallback_dir = str(downloads) if downloads.exists() else str(Path.home())
        start_dir = self.config.get("last_browse_dir", fallback_dir)
        exe_path, _ = QFileDialog.getOpenFileName(
            self, "Select File to Run in Prefix", start_dir,
            "Windows files (*.exe *.msi *.bat *.cmd);;All files (*)"
        )
        if not exe_path:
            return
        self.config["last_browse_dir"] = str(Path(exe_path).parent)
        merge_save_config({"last_browse_dir": self.config["last_browse_dir"]})

        # Prefix resolution — resolve_prefix(), the same as the game launch, so
        # this can never install into a different folder than the game runs in.
        # Only the prefix folder itself is created on demand; a missing parent
        # (unmounted drive, deleted custom folder) aborts instead. See
        # prepare_prefix_for_run.
        pfx, _pfx_err = prepare_prefix_for_run(game)
        if _pfx_err:
            NAGOMessageBox.warning(self, "Prefix Not Available", _pfx_err)
            return

        proton_arg = _runner["proton_arg"]
        env = _prefix_run_env(_runner, pfx, exe_path,
                              also_share=(game.get("exe_path") or "",
                                          game.get("install_dir") or ""))
        # Same rule as a launch into a shared prefix: with something already
        # running here, umu's default verb waits for the prefix to go idle, so
        # the file just sits there with no window. See the launch path.
        _busy_with = _nago_entries_running_in_prefix(pfx)
        if _busy_with and not _runner["native_wine"]:
            env["PROTON_VERB"] = "runinprefix"
            _NAGOLog.launch(f"[run-in-prefix] prefix in use by {', '.join(_busy_with)} "
                            f"— PROTON_VERB=runinprefix")
        if game.get("vn_jp_locale"):
            # The game's Japanese locale switch (saved): same variables as a
            # launch. Proton only passes LC_ALL on via HOST_LC_ALL.
            env["LANG"], env["LANGUAGE"] = "ja_JP.UTF-8", "ja_JP"
            if _runner["native_wine"]:
                env["LC_ALL"] = "ja_JP.UTF-8"
            else:
                env["HOST_LC_ALL"] = "ja_JP.UTF-8"
            _NAGOLog.launch("[run-in-prefix] Japanese locale on (LANG=ja_JP.UTF-8)")
        raw_env = (game.get("env_vars") or "").strip()
        if raw_env:
            # Filtered — see apply_user_env(). This was the reported bypass:
            # a game's env field could run the file in a different prefix or
            # under a different Proton than the one NAGO records for it.
            _blocked = apply_user_env(env, LibraryPage._parse_env_vars(raw_env))
            if _blocked:
                self.status_message.emit(
                    f"Ignored {len(_blocked)} reserved env var(s): {', '.join(_blocked)}"
                )
        no_wine_menu_entries(env)
        no_xalia(env)
        # Settings › Wine & Proton scaling rule, for this run only (see
        # wine_reg._prefix_run_scale). Games pass their exe so picking the
        # game itself is never scaled; a Utility's own exe is fair game.
        _dpi_gen, _worker_dpi, _dpi_note = _prefix_run_scale(
            pfx, exe_path, "" if game.get("is_tool") else (game.get("exe_path") or ""),
            _busy_with, native_wine=_runner["native_wine"])

        cwd = str(Path(exe_path).parent)
        worker = _RunInPrefixWorker(umu_bin, exe_path, env, cwd,
                                    native_wine=_runner["native_wine"],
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
        worker.start()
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
        if src_id == target_id:
            return
        cat_id = getattr(self, "_current_category_id", None)
        ids = [g["id"] for g in self._games]
        if src_id not in ids:
            return
        if target_id != -1 and target_id not in ids:
            return

        new_order = [gid for gid in ids if gid != src_id]
        if target_id == -1:
            new_order.append(src_id)
        else:
            tgt_idx = new_order.index(target_id)
            new_order.insert(tgt_idx, src_id)

        if new_order == ids:
            return

        # Replace only the slots occupied by visible cards. Numbering the
        # filtered subset from zero collides with hidden and unmatched cards.
        con = db_con()
        try:
            scope = self._all_games
            if cat_id is not None:
                positions = dict(con.execute(
                    "SELECT game_id, sort_pos FROM game_categories WHERE category_id=?",
                    (cat_id,)
                ))
                scope = sorted((g for g in scope if g["id"] in positions),
                               key=lambda g: (positions[g["id"]], g["name"].lower()))

            visible = set(ids)
            if not visible.issubset(g["id"] for g in scope):
                return  # category membership changed during the drag
            replacements = iter(new_order)
            full_order = [next(replacements) if g["id"] in visible else g["id"]
                          for g in scope]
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
        key = self.config.get("sgdb_key", "").strip().strip('"').strip("'")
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
        self._dw = SGDBWorker(self.config.get("sgdb_key", ""))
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
            self._cards[gid]._has_cover = False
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
