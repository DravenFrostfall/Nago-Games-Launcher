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
    _fmt_stamp_short, _pil_image, _util, _utils, ART_PATH, LUDUSAVI_AUTO_BACKUPS,
    NAGO_HOME, OPTISCALER_HOME, UTIL_NOUN,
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
from .icons import ph_icon, WINDOWS_EXE_EXTS
from .widgets_base import _NAGODialog, NAGOCheckBox, NAGOMessageBox, NAGOSmoothScroller
from .prefix import (
    _norm_prefix_path, _set_pdeathsig_sigterm, _trash_or_delete_path,
    apply_user_env, derive_prefix_path, find_prefix_references, find_umu_run,
    host_locale_available, log_locked_folders, mangohud_add_launcher_blacklist, mangohud_add_no_display,
    mangohud_fps_cycle, parse_dll_overrides,
    MANGOHUD_FPS_CYCLE_EXTRA, mangohud_uncapped_config, merge_mangohud_fps_limit,
    nago_fps_cycle, NAGO_MANAGED_ENV, parse_env_lines, prefix_location_error,
    prepare_prefix_for_run, resolve_prefix, slugify,
)
from .optiscaler import (
    optiscaler_cleanup_when_idle, optiscaler_deploy, optiscaler_forget_game,
    optiscaler_route, optiscaler_sweep_stale, parse_opti_setting,
    PROTON_OPTISCALER_NAMES,
)
from .display import _HDR_HOLDERS, _join_shell, invalidate_display_probe
from .tools import (
    _ago, _filesystem_share_root, _game_shader_cache_dir, _newest_local_auto_proton,
    _per_game_shader_cache_on, _UMU_CHECK_EVERY_S, _umu_mark, _umu_since,
    build_umu_env, find_ludusavi, SteamPlaytimeWorker,
)
from .saves_ui import (
    _write_auto_backup_db, LudusaviBackupWorker, LudusaviFindWorker,
    ManualBackupWorker,
)
from .proton import find_system_wine, resolve_proton_value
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
    _apply_tool_dpi_direct, _dpi_claim, _prefix_service_images, _restore_tool_dpi,
    _SVC_GRACE_S, _SVC_KILL_AFTER_S, _wine_procs_by_prefix,
)
from .run_in_prefix import _fire_steam_exit_post_cmd_async, _RunInPrefixWorker
from .stores import nwjs_launch_cmd, nwjs_pin_session_auth, nwjs_runtime_ok
from .library_grid import _LibraryGrid
from .removal import (
    _comet_gameplay_dirs, _db_rows, _game_backup_dirs, _install_delete_target,
    _install_inside, _LEGACY_DX_ENV, _move_to_trash, _pending_wipes,
    _prefix_wipe_target, _rmtree_checked, _set_pending_wipes, _shader_cache_target,
    _wipe_entry_data, _wipe_paths, history_add, history_keep_icon,
    RemoveEntryDialog,
)
from .art_workers import _thumb_cache_path, SGDBWorker, ThumbnailWorker
from .cards import GameCard
from .install_detect import _win_path_for_wine
from .game_dialog import GameDialog
from .art_dialogs import _art_src_of, _set_art_src, ArtPickerDialog
from . import theme  # live settings: read as theme.NAME so changes are seen


# ── Library Page ───────────────────────────────────────────────────────────────
class LibraryPage(QWidget):
    status_message = pyqtSignal(str)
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
        # gid -> monotonic time Play was pressed (see _launch_timing).
        self._launch_t0: dict = {}
        self._dx_result.connect(self._dx_store)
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
                if self._show_hidden:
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
        _pre_notes = self._preflight_launch(game)
        if _pre_notes is None:
            return
        self._launching_games.add(gid)
        self._launch_t0[gid] = time.monotonic()     # launch-time log (_launch_timing)
        self._launch_clicked[gid] = time.monotonic()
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
            subprocess.Popen(cmd, shell=True,
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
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

        Phase 2 keeps its own copies of the umu / Wine / Steam checks as a
        backstop (something could vanish while prep runs); its finally block
        undoes HDR and comet on those rare paths.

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

        _nwjs_cfg_path = (load_config().get("nwjs_path", "") or "").strip()
        _nwjs_active = (bool(game.get("use_nwjs")) and nwjs_runtime_ok(_nwjs_cfg_path))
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
        _nwjs_fallback = (not _nwjs_active
                          and Path(game.get("exe_path") or "").suffix.lower()
                              in WINDOWS_EXE_EXTS)
        _needs_runner = (not _nwjs_active
                         and (gtype in ("proton", "gog") or _nwjs_fallback))
        if _needs_runner:
            _proton = game.get("proton_path") or self.config.get("default_proton", "")
            if _proton == SYSTEM_WINE_SENTINEL:
                if not find_system_wine():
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

    def _launch_game_phase2(self, prep: dict):
        # Phase 2 of 2 — everything Qt-touching and state-mutating, on the
        # main thread: env/cmd build, Popen, card state, dialogs, DB writes.
        from .launch import _log_launch, _UpscalerLaunchWorker  # late import: launch imports this module
        game = prep.get("game") or {}
        gid  = game.get("id")
        # Popped FIRST, before anything that can raise: _on_prep_finished
        # reads "worker still mapped" as "phase 2 never ran" and would undo
        # this launch's HDR claim if it found it here.
        self._launch_prep_workers.pop(gid, None)
        log_file = None  # initialised here so the except handler can close it on crash
        # Set once the game process exists and is tracked. Until then, the
        # finally block treats the launch as aborted and undoes what prep did
        # (HDR switch, comet), whichever way phase 2 is left — an early
        # return, an exception, or a dialog-and-return backstop below.
        _spawned = False
        try:
            # Surface any fail-soft prep warnings (pre-cmd timeout/failure).
            for _w in prep.get("warnings", []):
                self.status_message.emit(_w)
            # Prep results computed by _LaunchPrepWorker (phase 1).
            _hdr_will_fire    = prep["hdr_will_fire"]
            _hdr_tool_used    = prep["hdr_tool_used"]
            _hdr_capable_list = prep["hdr_capable"]
            _hdr_post_cmd     = prep["hdr_post_cmd"]
            _gamescope_active = prep["gamescope_active"]
            # Fold this launch's restore command into the claim made at the
            # Play click. Merged rather than assigned: if another HDR game
            # exited while this one was in prep, its restore was handed to
            # this claim (see _release_hdr) and must not be overwritten.
            if _hdr_will_fire:
                self._hdr_games[gid] = _join_shell(self._hdr_games.get(gid, ""),
                                                   _hdr_post_cmd)
            # comet was started by prep (its token refresh can block). Track
            # it right away so every exit path below — including an aborted
            # launch — reaches it through _stop_comet.
            if prep.get("comet_proc") is not None:
                self._comet_procs[gid] = prep["comet_proc"]

            # Per-game extras applied to all launch types
            launch_args = self._parse_launch_args(game.get("launch_args", ""))
            extra_env   = self._parse_env_vars(game.get("env_vars", ""))
            # What the user typed for this entry, kept apart from everything
            # the switches below add to extra_env. Rule 12: at apply time the
            # order is NAGO's switches -> global env -> this, so a typed
            # variable always beats a checkbox (it used to be overwritten
            # here, e.g. a typed PROTON_NO_ESYNC=1 launched as 0).
            _typed_env  = dict(extra_env)

            # Japanese locale — stored separately, injected at launch only.
            # Proton recommends HOST_LC_ALL over a raw LC_ALL (Proton sets its own
            # LC_ALL internally and only honours HOST_LC_ALL for host-side overrides),
            # so a bare LC_ALL can be silently dropped. JP locale is gated to
            # Proton/GOG, so HOST_LC_ALL is always the right target here.
            if game.get("vn_jp_locale"):
                extra_env.update({
                    "LANG":        "ja_JP.UTF-8",
                    "HOST_LC_ALL": "ja_JP.UTF-8",
                    "LANGUAGE":    "ja_JP",
                })
                # System Wine (Tools) has no Proton script to turn HOST_LC_ALL
                # into LC_ALL, and uses the host's own locales — so set LC_ALL
                # directly and say so if the locale isn't installed (Wine then
                # silently falls back to your own locale). Proton runs inside
                # umu's runtime, which generates missing locales itself.
                if game.get("proton_path") == SYSTEM_WINE_SENTINEL:
                    extra_env["LC_ALL"] = "ja_JP.UTF-8"
                    if not host_locale_available("ja_JP.UTF-8"):
                        _NAGOLog.launch("[warn] Japanese locale: ja_JP.UTF-8 isn't installed "
                                        "on this system — System Wine will use your own "
                                        "locale (Fedora: sudo dnf install glibc-langpack-ja)")
            # Proton toggles
            # Excludes system-Wine Tools (SYSTEM_WINE_SENTINEL): PROTON_*/DXVK_HDR
            # below are Proton wrapper-script and DXVK env vars. Plain Wine reads
            # neither — DXVK isn't bundled with a distro Wine package the way it
            # is with every Proton build, and there's no wrapper script to read
            # PROTON_NO_ESYNC etc. Sending them would be inert noise at best;
            # excluding them keeps the launch-env dump in Logs honest about what
            # this runner actually consumes.
            # _nwjs_active: this entry is flagged for NW.js AND the configured
            # runtime is usable right now. Computed once and reused by the
            # command builder below. False for a stale flag (runtime cleared,
            # moved or deleted), which is what makes the Proton path the
            # automatic fallback rather than an error. The "ticked but
            # unusable" question is asked in _preflight_launch, before prep.
            _nwjs_cfg_path = (load_config().get("nwjs_path", "") or "").strip()
            _nwjs_active = (bool(game.get("use_nwjs")) and nwjs_runtime_ok(_nwjs_cfg_path))
            # Gated HERE rather than at the ~54 call sites that read it: with
            # the override active the process being launched is the NW.js
            # binary, which reads none of PROTON_*. Inert either way, but it
            # would otherwise fill the launch log with variables that cannot
            # apply and imply Proton is involved when it isn't.
            # A Windows executable cannot run as a native Linux process, so it
            # goes to Proton whenever the NW.js override is not active — no
            # matter what the runner says. Deliberately NOT gated on use_nwjs:
            # three separate paths land a .exe on a "native" entry, and all
            # three crashed with OSError [Errno 8] Exec format error before
            # this check existed —
            #   • ticking the NW.js box, then unticking it (measured: id 223)
            #   • switching the runner to Native by hand on a .exe entry
            #   • rows saved Native with a .exe by a build predating the
            #     WINDOWS_EXE_EXTS suffix logic
            # Gating on the flag only covered the first, and only while the
            # flag was still set — which is exactly when it wasn't needed.
            #
            # Safe without any prior setup: resolve_prefix creates the prefix on
            # first launch when missing, and an empty proton_path already falls
            # back to config["default_proton"] a few lines below.
            _nwjs_fallback = (not _nwjs_active
                              and Path(game.get("exe_path") or "").suffix.lower()
                                  in WINDOWS_EXE_EXTS)
            if _nwjs_fallback and game["game_type"] == "native":
                _NAGOLog.launch("runner         native entry has a Windows executable "
                                "\u2014 launching through Proton")
            # _nwjs_fallback is included so the fallback entry gets real Proton
            # env despite its runner reading "native".
            _is_proton_runtime = ((game["game_type"] in ("proton", "gog") or _nwjs_fallback)
                                  and game.get("proton_path") != SYSTEM_WINE_SENTINEL
                                  and not _nwjs_active)
            if game.get("use_wined3d") and _is_proton_runtime:
                extra_env["PROTON_USE_WINED3D"] = "1"
            if game.get("use_wow64") and _is_proton_runtime:
                extra_env["PROTON_USE_WOW64"] = "1"
            if game.get("legacy_dx") and _is_proton_runtime:
                extra_env.update(_LEGACY_DX_ENV)
            # PROTON_ENABLE_WAYLAND only does anything inside the Proton runtime.
            # Native games ignore it but it'd still get logged as an "added" env
            # var — cleaner to not set it at all unless the runtime can read it.
            # Under gamescope, Wine's Wayland driver must be OFF: the game
            # has to draw into gamescope's XWayland, not reach past it to the
            # desktop's Wayland session (GE's docs: don't combine the two).
            # Saying nothing used to be enough, but Proton Wineland turns the
            # Wayland driver ON by default, so it has to be said explicitly.
            # Both spellings: the build reads them in turn, the last one wins.
            # A Wayland value the user typed (this entry or the global env)
            # wins — Rule 12 — and NAGO then sets neither spelling, or its
            # other "0" would still override the user's one.
            _user_wl = {"PROTON_ENABLE_WAYLAND", "PROTON_USE_WAYLAND"} & (
                set(_typed_env) | set(parse_env_lines(self.config.get("global_env", ""))))
            if _gamescope_active and _is_proton_runtime and not _user_wl:
                extra_env["PROTON_ENABLE_WAYLAND"] = "0"
                extra_env["PROTON_USE_WAYLAND"] = "0"
            if (game.get("use_wayland")
                and not game.get("upscale_enabled")
                and not _gamescope_active
                and _is_proton_runtime):
                extra_env["PROTON_ENABLE_WAYLAND"] = "1"
                # PROTON_USE_WAYLAND: confirmed via GE-Proton's own script
                # (grep) to map to the SAME compat flag ("wayland") as
                # PROTON_ENABLE_WAYLAND via consecutive check_environment()
                # calls — a genuine synonym, not a separate mechanism (same
                # confirmation method used for PROTON_USE_HDR). Mirrored here
                # for the same reason it matters far more below: check_environment
                # applies each PRESENT var in call order, so an inherited or
                # per-game PROTON_USE_WAYLAND with a different value than
                # PROTON_ENABLE_WAYLAND can silently override it — this isn't
                # just redundancy, it's closing a real override path.
                extra_env["PROTON_USE_WAYLAND"] = "1"
            if game.get("hdr_enabled") and not game.get("upscale_enabled"):
                if _gamescope_active:
                    # Gamescope owns the HDR pipeline — inject DXVK_HDR=1 only;
                    # PROTON_ENABLE_WAYLAND/HDR are not needed and would conflict.
                    # DXVK_HDR is only meaningful for DXVK (Proton/GOG); native
                    # games don't use DXVK, so don't pollute their env either.
                    # Also gated on gamescope actually supporting --hdr-enabled
                    # (v3.13+): otherwise the game would output HDR10 into an
                    # SDR gamescope surface → washed-out colours.
                    if _is_proton_runtime and prep["gamescope_hdr_ok"]:
                        extra_env["DXVK_HDR"] = "1"
                elif _is_proton_runtime:
                    # PROTON_ENABLE_HDR/WAYLAND are Proton-only. For native HDR
                    # the kscreen-doctor mode flip (run as the pre-cmd above)
                    # is the only thing actually needed.
                    extra_env["PROTON_ENABLE_WAYLAND"] = "1"
                    extra_env["PROTON_USE_WAYLAND"] = "1"  # synonym, see note above
                    extra_env["PROTON_ENABLE_HDR"] = "1"
                    # PROTON_USE_HDR: confirmed via GE-Proton's own proton
                    # script (grep) to be a second accepted spelling of the
                    # SAME compat flag as PROTON_ENABLE_HDR — both map to
                    # "hdr" via consecutive check_environment() calls, not two
                    # different mechanisms. Safe to set alongside it. Inert on
                    # builds that don't parse this name (e.g. Proton-CachyOS,
                    # which reads neither HDR var at all — confirmed absent
                    # from its script). NOT extended to the gamescope branch
                    # above: that branch deliberately sets neither HDR var,
                    # gamescope owns HDR there and stacking flags on top of
                    # it is the one combination in this feature already known
                    # to conflict.
                    extra_env["PROTON_USE_HDR"] = "1"
            # FSR4 Upgrade — replace the game's bundled FSR 3.1 DLL
            if _is_proton_runtime:
                _fsr4_upgrade = (game.get("fsr4_upgrade") or "").strip()
                if _fsr4_upgrade:
                    # Always 1: a version saved before the list was dropped
                    # (4.1.0 …) may be one current Proton refuses to fetch. A
                    # pin in the entry's Env field still overrides this.
                    extra_env["PROTON_FSR4_UPGRADE"] = "1"
                    # Proton Wineland never reads PROTON_FSR4_UPGRADE (checked
                    # in its launch script, release 20261119): its one switch
                    # for upscaler downloads is PROTON_UPSCALER_UPGRADE=1 —
                    # FSR 4 on AMD, plus DLSS/XeSS where the GPU supports them.
                    # Each variable is inert on the build that doesn't read it.
                    extra_env["PROTON_UPSCALER_UPGRADE"] = "1"
                # OptiScaler is NOT handed to Proton (PROTON_USE_OPTISCALER):
                # Proton installs it prefix-wide, where store launchers load
                # it too. NAGO puts its own copy beside the game's exe instead
                # — see the optiscaler block after the env layers below.
            # Esync/fsync/ntsync — always emit explicit 1/0 rather than only
            # setting on disable. Verified against the actual GE-Proton wrapper
            # script (check_environment()'s nonzero() parser, not presence-only):
            # explicit "0" correctly forces the script's else-branch (sync ON),
            # identical outcome to omitting the var, on every current build.
            # No functional change vs. the old conditional-only behavior — this
            # exists so the launch-env dump in Logs is self-documenting instead
            # of requiring the reader to know the script's default branch.
            #
            # ntsync gets both PROTON_NO_NTSYNC and PROTON_USE_NTSYNC, inverted
            # against each other, because two conventions are genuinely live in
            # the wild: GE-Proton10-10+/official Proton 11 read PROTON_NO_NTSYNC
            # (opt-out, default-on); GE-Proton10-9 reads PROTON_USE_NTSYNC
            # (opt-in, default-off) and was confirmed (grep) to not read
            # PROTON_NO_NTSYNC at all — and vice versa, 10-10 was confirmed to
            # not read PROTON_USE_NTSYNC. Each var is inert noise on the build
            # that doesn't read it, so sending both is safe on every build
            # checked, with no Proton-version detection needed.
            #
            # CORRECTION 02-09-2026: this block previously listed "current
            # CachyOS" among the PROTON_NO_NTSYNC readers. A fresh grep of both
            # installed CachyOS builds returns ZERO ntsync hits of any kind —
            # Proton-CachyOS does not implement the toggle at all, under either
            # name. GE-Proton 11-6 does: check_environment("PROTON_NO_NTSYNC",
            # "nontsync") -> WINENTSYNC. Keep sending both regardless: the pair
            # is inert where unread, and PROTON_USE_NTSYNC still has a confirmed
            # reader in GE-Proton10-9, which a user may install at any time.
            # Do NOT drop either var on the strength of a current-builds-only
            # grep — that is exactly the reasoning that produced this error.
            # esync/fsync have only ever had the disable-only flag — no "USE_"
            # variant exists or has existed for either, confirmed via source
            # and web search — so they don't get this treatment.
            #
            # PROTON_NO_ESYNC is listed by Valve as "Obsoleted in Proton 11.0"
            # (verified against the proton_11.0 README's runtime options table,
            # where it sits with PROTON_USE_SECCOMP/PROTON_USE_D9VK rather than
            # the live options). That README describes UPSTREAM Proton ONLY.
            # Hardware greps 02-09-2026 show both forks NAGO actually targets
            # still parse it: Proton-CachyOS (check_environment("PROTON_NO_ESYNC",
            # "noesync") -> WINEESYNC=0) and GE-Proton 11-6 (3 hits). So it is
            # LIVE on every installed runner, not legacy. The checkbox label was
            # "No esync *" with a legacy asterisk; that marker was removed for
            # this reason — do not re-add it from the README alone.
            # It's sent unconditionally either way: effective where read,
            # ignored where not, no runner-version detection needed. Note
            # PROTON_NO_FSYNC and PROTON_NO_NTSYNC are NOT obsoleted — both are
            # still live entries in that same 11.0 table — so do not extend the
            # legacy treatment to them without re-checking the README.
            if _is_proton_runtime:
                extra_env["PROTON_NO_ESYNC"]   = "1" if game.get("no_esync")  else "0"
                extra_env["PROTON_NO_FSYNC"]   = "1" if game.get("no_fsync")  else "0"
                _no_ntsync = bool(game.get("no_ntsync"))
                extra_env["PROTON_NO_NTSYNC"]  = "1" if _no_ntsync else "0"
                extra_env["PROTON_USE_NTSYNC"] = "0" if _no_ntsync else "1"
            # Video decode mode — Proton-only var. Confirmed by grepping the
            # user's actual installed proton scripts (not assumed from docs):
            # NAGO was sending PROTON_MEDIA_USE_GST, which appears in ZERO of
            # six installed Proton builds (GE-Proton10-14, GE-Proton9-4,
            # Proton-GE Latest, UMU-Proton-10.0-4, and both Proton-CachyOS
            # builds). The correct name — PROTON_MEDIA_FORCE_GST — exists
            # only on the two Proton-CachyOS builds; none of the GE/UMU-Proton
            # builds have a GStreamer-forcing mechanism under any name, so
            # this checkbox is a genuine no-op there regardless of spelling.
            # Both names are sent: an env var check_environment() doesn't
            # recognize is simply skipped, not an error, so the old spelling
            # costs nothing to keep as a fallback for any fork that reads it.
            _vdm = game.get("video_decode_mode", "default") or "default"
            if _vdm == "winegstreamer" and _is_proton_runtime:
                extra_env["PROTON_MEDIA_FORCE_GST"] = "1"
                extra_env["PROTON_MEDIA_USE_GST"] = "1"

            # Global env vars — loaded from config, applied before per-game vars
            # so per-game always wins. Parse newline-separated KEY=VALUE pairs.
            global_env = parse_env_lines(self.config.get("global_env", ""))
            # Split: _auto_env = what the switches produced, extra_env = only
            # what the user typed (see _typed_env above).
            _auto_env = {k: v for k, v in extra_env.items()
                         if k not in _typed_env or _typed_env[k] != v}
            extra_env = _typed_env
            _wine_native = False    # set per branch below; the launch-time log reads it

            if game["game_type"] == "steam":
                appid = (game.get("exe_path") or "").strip()
                if not appid:
                    NAGOMessageBox.warning(None, "No Steam Game",
                                        "This entry has no Steam appid stored. Edit the game and pick one.")
                    return
                # Use the steam:// URL — Steam handles Proton, runtime, cloud saves, etc.
                # Try `steam` command first; fall back to xdg-open which respects the protocol handler.
                steam_url = f"steam://rungameid/{appid}"
                steam_bin = shutil.which("steam") or shutil.which("steam-runtime")
                if steam_bin:
                    cmd = [steam_bin, steam_url]
                elif shutil.which("xdg-open"):
                    cmd = ["xdg-open", steam_url]
                else:
                    NAGOMessageBox.warning(None, "Steam Not Found",
                                        "Couldn't find the steam command on your PATH. "
                                        "Make sure Steam is installed and accessible.")
                    return
                env = os.environ.copy()
                # Note: launch_args are intentionally NOT appended for Steam-type games —
                # Steam manages per-game launch options through its own UI.
            elif _nwjs_active:
                # NW.js override — checked BEFORE the native/proton branches so
                # it wins for either runner, though in practice the entry is a
                # Proton one (its exe is a Windows .exe; that is what made it an
                # RPG Maker MV/MZ game in the first place).
                #
                # Falls through to the normal branches whenever the runtime is
                # not usable: _nwjs_active already folded in nwjs_runtime_ok, so
                # clearing the path in Settings, moving the folder or deleting
                # the binary silently reverts the entry to Proton rather than
                # failing the launch. Nothing the user has to notice or fix.
                _nw_bin = (load_config().get("nwjs_path", "") or "").strip()
                env = os.environ.copy()
                cmd = nwjs_launch_cmd(game["exe_path"], _nw_bin,
                                      self._parse_launch_args(game.get("launch_args", "")))
                cwd = str(Path(game["exe_path"]).parent)
                _NAGOLog.launch(f"NW.js          {_nw_bin}")
                _NAGOLog.launch(f"NW.js game dir {cwd}")
                # HOME set in the env vars (per-game over global, the same
                # precedence as the merge below): the user is redirecting a
                # home-seeking save plugin. The merge applies their value;
                # this only keeps X11/audio auth pointed at the real home so
                # the redirect can't break the window or sound, and logs where
                # HOME ends up. NAGO never redirects HOME or creates a folder
                # on its own — see nwjs_pin_session_auth.
                _nw_home_env = (extra_env.get("HOME") or global_env.get("HOME") or "").strip()
                if _nw_home_env:
                    nwjs_pin_session_auth(env)
                    _NAGOLog.launch(f"NW.js home     {_nw_home_env}  (from env vars)")
            elif game["game_type"] == "native" and not _nwjs_fallback:
                # Auto-fix missing execute bit — common after extracting a new
                # version from an archive. The user explicitly chose this file
                # as the game executable, so chmod +x is safe and expected.
                _native_exe = Path(game["exe_path"])
                if _native_exe.exists() and not os.access(str(_native_exe), os.X_OK):
                    try:
                        _native_exe.chmod(_native_exe.stat().st_mode | 0o111)
                        _NAGOLog.launch(f"auto-chmod +x  {_native_exe}")
                    except Exception as _ce:
                        _NAGOLog.launch(f"[warn] chmod +x failed: {_ce}")
                # RenPy games ship a matching binary under lib/py3-linux-x86_64/
                # and lib/linux-x86_64/ that also needs the execute bit. Strip
                # the .sh extension from the exe name and chmod it in both dirs
                # if found. Done every launch — cheap, and handles re-extracts.
                _renpy_stem = _native_exe.stem
                for _renpy_lib in ("lib/py3-linux-x86_64", "lib/linux-x86_64"):
                    _renpy_bin = _native_exe.parent / _renpy_lib / _renpy_stem
                    if _renpy_bin.exists() and not os.access(str(_renpy_bin), os.X_OK):
                        try:
                            _renpy_bin.chmod(_renpy_bin.stat().st_mode | 0o111)
                            _NAGOLog.launch(f"auto-chmod +x  {_renpy_bin}")
                        except Exception as _ce:
                            _NAGOLog.launch(f"[warn] chmod +x renpy bin failed: {_ce}")
                cmd = [game["exe_path"], *launch_args]
                env = os.environ.copy()
            else:
                # umu is unconditional for all Proton games

                # Resolve this game's prefix, id-anchored and pinned.
                # resolve_prefix honors a stored path as-is (custom override
                # or canonical pin, created by umu on first launch if
                # missing), else self-heals an un-pinned legacy row by
                # id-exact folder match, else derives and pins the canonical
                # path — no slug-prefix scan, so a sibling's prefix can
                # never be selected.
                pfx = str(resolve_prefix(game, persist=True))
                # Same rule as Run in Prefix / Winecfg: never start into a
                # prefix whose location is missing (unmounted drive).
                _loc_err = prefix_location_error(pfx)
                if _loc_err:
                    _NAGOLog.launch(f"[abort] prefix location missing: {pfx}")
                    NAGOMessageBox.warning(None, "Prefix Not Available", _loc_err)
                    return

                proton = game.get("proton_path") or self.config.get("default_proton", "")
                # A pinned build that was deleted falls back to its closest
                # installed relative, the Settings default, or GE-Proton —
                # see resolve_proton_value.
                proton, _proton_note = resolve_proton_value(proton, self.config)
                if _proton_note:
                    _NAGOLog.launch(f"Proton fallback {_proton_note}")

                # System Wine fork — Tools only. proton_path can only carry this
                # sentinel when the dialog offered it (show_wine=True, gated on
                # is_tool in GameDialog), so a real game can never reach this
                # branch. Bypasses umu-run and Proton entirely: no Steam Runtime
                # sandbox, no protonfixes, none of the PROTON_*/DXVK env below
                # (see _is_proton_runtime's exclusion further up in this method).
                if proton == SYSTEM_WINE_SENTINEL:
                    _sw = find_system_wine()
                    if not _sw:
                        NAGOMessageBox.warning(
                            None, "System Wine Not Found",
                            f"This {_util} is set to launch with System Wine, but no "
                            "'wine' binary was found on PATH.\n\n"
                            "Install Wine via your package manager, or edit this "
                            f"{_util} and pick a Proton build instead."
                        )
                        return
                    cmd = [_sw["wine"], game["exe_path"], *launch_args]
                    env = os.environ.copy()
                    env["WINEPREFIX"] = pfx
                    _reg_bin = _sw["wine"]
                    _wine_native = True
                    _NAGOLog.launch(f"runner         system wine ({_sw['wine']})")
                else:
                    # umu is unconditional for every other Proton/GOG entry
                    umu_bin = find_umu_run()
                    if not umu_bin:
                        # Backstop only — _preflight_launch checks this before
                        # prep. The finally block undoes HDR/comet on return.
                        NAGOMessageBox.warning(
                            None, "umu-launcher Not Found",
                            "umu-launcher is required to launch Proton games but 'umu-run' isn't installed.\n\n"
                            "Install it from Settings → umu-launcher."
                        )
                        return

                    # umu's PROTONPATH expects a Proton DIRECTORY, not the proton script inside it.
                    # find_proton_installations() returns paths to the script (e.g. .../Proton - Experimental/proton),
                    # so strip the trailing /proton if it's a file, leaving the parent dir.
                    proton_arg = ""
                    if proton in (UMU_DEFAULT_SENTINEL, "GE-Proton"):
                        # Auto options: pass through untouched; build_umu_env interprets the
                        # sentinel as "no PROTONPATH" (UMU-Proton default) and "GE-Proton" as
                        # the latest-GE codename.
                        proton_arg = proton
                    elif proton:
                        p = Path(proton).resolve()
                        if p.is_file() and p.name == "proton":
                            proton_arg = str(p.parent)
                        elif p.is_dir():
                            proton_arg = str(p)
                        else:
                            # Path doesn't exist or is something else — treat as a codename like "GE-Proton"
                            proton_arg = proton
                    if not proton_arg:
                        # No selection at all → tell umu to fetch the latest GE-Proton automatically
                        proton_arg = "GE-Proton"

                    # Protonfix disabled (NAGO 04:20): never pass GAMEID or STORE to
                    # umu. The per-game protonfix matcher was applying the wrong game's
                    # fix (loose matcher), and GE-Proton already bundles the common
                    # fixes. Empty game_id → build_umu_env omits GAMEID → umu falls back
                    # to umu-default and applies no specific fix. Empty store → no STORE.
                    # Games launch identically; only the per-game fix injection stops.
                    game_id = ""
                    store   = ""

                    env = build_umu_env(os.environ.copy(),
                                        wineprefix=pfx, proton_path=proton_arg,
                                        game_id=game_id, store=store,
                                        extra_share_paths=[game.get("exe_path", "")],
                                        disable_protonfixes=True)
                    # Shared-prefix concurrency. umu defaults PROTON_VERB to
                    # waitforexitandrun, which blocks until the prefix's active
                    # wineserver exits — so starting a tool while its game is
                    # still running just sits there looking hung, with no error
                    # and no window. umu's own FAQ prescribes PROTON_VERB=
                    # runinprefix for the SECOND and later launches into one
                    # prefix, so set it only when a peer is genuinely running.
                    # Left unset otherwise: waitforexitandrun stays the default
                    # for normal single launches, which is what protonfixes and
                    # first-launch prefix setup expect.
                    #
                    # Deliberately NOT applied on the winetricks/winecfg path
                    # (_get_prefix_tool_env): umu's winetricks integration is
                    # implemented BY protonfixes, and protonfixes only runs
                    # under waitforexitandrun — forcing runinprefix there would
                    # break it. That path passes disable_protonfixes=False for
                    # the same reason.
                    try:
                        _peers = self._prefix_peers_running(pfx, gid)
                    except Exception:
                        _peers = []
                    if _peers:
                        env["PROTON_VERB"] = "runinprefix"
                        _NAGOLog.launch(
                            f"shared prefix    {len(_peers)} peer(s) already running in this "
                            f"prefix ({', '.join(_peers)}) — PROTON_VERB=runinprefix")
                        # umu's FAQ also requires each concurrent launch's Proton
                        # config to be otherwise equivalent. NAGO lets each row pin
                        # its own proton_path, so a tool on GE-Proton sharing a
                        # prefix with a game on Proton-CachyOS is expressible and
                        # is exactly the mismatch that has corrupted prefixes here
                        # before. Can't safely block it (the peer is already live),
                        # so surface it instead of failing silently.
                        try:
                            _mismatch = self._prefix_peer_runner_mismatch(pfx, gid, proton_arg)
                        except Exception:
                            _mismatch = []
                        if _mismatch:
                            self.status_message.emit(
                                f"Warning: running in a prefix already in use by "
                                f"{', '.join(_mismatch)} under a different Proton build — "
                                f"this can corrupt the prefix.")
                            _NAGOLog.launch(
                                f"shared prefix    RUNNER MISMATCH vs {', '.join(_mismatch)} "
                                f"(this launch: {proton_arg})")
                    # ── Launch speed (see _UMU_CHECK_EVERY_S) ──
                    # Runtime update check: at most once a day. Through
                    # _auto_env, so a UMU_RUNTIME_UPDATE you set wins (Rule 12).
                    _rt_ago = _umu_since("runtime")
                    if _rt_ago is not None and _rt_ago < _UMU_CHECK_EVERY_S:
                        _auto_env["UMU_RUNTIME_UPDATE"] = "0"
                        _NAGOLog.launch(f"umu runtime      update check skipped (checked {_ago(_rt_ago)})")
                    else:
                        _umu_mark("runtime")
                        _NAGOLog.launch("umu runtime      update check (daily)")
                    # Auto runners: the newest local build for the rest of the
                    # day instead of asking GitHub on every launch.
                    _auto_kind = ("UMU-Proton" if proton_arg in (UMU_DEFAULT_SENTINEL, "umu", "UMU-Proton")
                                  else "GE-Proton" if proton_arg == "GE-Proton" else "")
                    if _auto_kind:
                        _local = _newest_local_auto_proton(_auto_kind)
                        _p_ago = _umu_since(_auto_kind)
                        if _local and _p_ago is not None and _p_ago < _UMU_CHECK_EVERY_S:
                            env["PROTONPATH"] = _local
                            _NAGOLog.launch(f"auto proton      {_auto_kind} → {Path(_local).name} "
                                            f"(local; GitHub checked {_ago(_p_ago)})")
                        else:
                            _umu_mark(_auto_kind)
                            _NAGOLog.launch(f"auto proton      {_auto_kind}: umu checks GitHub for the latest (daily)")
                    cmd = [umu_bin, game["exe_path"], *launch_args]
                    _reg_bin = umu_bin
                    _wine_native = False

                # Tool UI Scale: apply the LogPixels override INSIDE the child
                # command (shell-chained before the exe) instead of calling
                # _set_prefix_dpi() here — that's a synchronous call taking seconds,
                # which would freeze the main thread on every launch click (the
                # known spinner-starvation trap). Same two registry keys
                # _set_prefix_dpi documents. Restore happens in the exit poll via
                # _tool_dpi_restore (registered at spawn below).
                #
                # Moved out of the umu-only branch above (was nested one level
                # deeper, keyed to `umu_bin` directly) — it was silently skipped
                # for every System Wine tool, since that branch never runs
                # umu_bin at all. Tool Scale "not working" under Wine was this:
                # the override never ran, not that Wine ignored it. _reg_bin is
                # set at the tail of both branches above, so `reg add`/`reg
                # delete` always targets whichever binary actually launched —
                # real Wine understands the identical `reg add` subcommand
                # umu/Proton use, so no separate wine-specific logic is needed
                # here, only the right binary.
                _tool_dpi = int(game.get("tool_dpi", 0) or 0)
                _tool_dpi_wrapped = bool(game.get("is_tool")) and _tool_dpi > 0
                # Compat-flag path — System Wine only. LogPixels alone scales
                # window-manager chrome (title bar, borders) via Wine's own UI
                # metrics, but doesn't bitmap-stretch a DPI-unaware app's own
                # content — that needs the AppCompatFlags\Layers "force scaling"
                # flag too (~ HIGHDPIAWARE, the same trick used on real Windows
                # for legacy apps). Confirmed Proton doesn't need this — its
                # Wine fork already applies it more completely — so it's scoped
                # to _wine_native to avoid writing a key Proton doesn't want.
                _win_exe_path = (_win_path_for_wine(game.get("exe_path", ""))
                                if (_tool_dpi_wrapped and _wine_native) else "")
                if _tool_dpi_wrapped:
                    # Fast path: prefix idle → write the values straight into
                    # user.reg (milliseconds) and launch the tool on its own.
                    # Busy, or a never-run prefix with no user.reg yet → the
                    # umu/wine `reg add` chain below, exactly as before.
                    # Claim first: it records the values in place before the
                    # override, which the exit restore puts back.
                    _dpi_gen = _dpi_claim(pfx, _win_exe_path)
                    _dpi_direct = _apply_tool_dpi_direct(pfx, _tool_dpi, _win_exe_path)
                    _dpi_how = {"written": "written to user.reg",
                                "unchanged": "already set in user.reg"}.get(
                        _dpi_direct, "via reg add chain (prefix busy or no user.reg yet)")
                if _tool_dpi_wrapped and not _dpi_direct:
                        _reg_cmds = []
                        for _key in (r"HKEY_CURRENT_USER\Control Panel\Desktop",
                                     r"HKEY_CURRENT_USER\Software\Wine\Fonts"):
                            _reg_cmds.append(shlex.join(
                                [_reg_bin, "reg", "add", _key,
                                 "/v", "LogPixels", "/t", "REG_DWORD",
                                 "/d", str(_tool_dpi), "/f"]) + " >/dev/null 2>&1")
                        if _win_exe_path:
                            _reg_cmds.append(shlex.join(
                                [_reg_bin, "reg", "add",
                                 r"HKEY_CURRENT_USER\Software\Microsoft\Windows NT"
                                 r"\CurrentVersion\AppCompatFlags\Layers",
                                 "/v", _win_exe_path, "/t", "REG_SZ",
                                 "/d", "~ HIGHDPIAWARE", "/f"]) + " >/dev/null 2>&1")
                        # Force a fresh wineserver session before the real launch —
                        # Wine only. Root cause of "LogPixels is correctly in the
                        # registry but the app still doesn't scale, though winecfg
                        # does work": `wine reg add` and the tool's own `wine
                        # tool.exe` are two separate wine invocations chained in
                        # one shell command, and Wine keeps its per-prefix
                        # wineserver alive ~3s after a client disconnects to avoid
                        # restart overhead — so the tool's process was very likely
                        # joining that SAME still-warm session rather than
                        # negotiating DPI fresh. winecfg's normal use (set, close,
                        # launch separately later) naturally gets a cold session;
                        # this chain didn't. `wineserver -k` blocks until the
                        # server actually exits — confirmed registry-writer child
                        # is not a hung process needing the harsher /proc-scan
                        # backstop _kill_wineserver_for_prefix() exists for, so
                        # the plain shell command is sufficient here and doesn't
                        # need that heavier, synchronous Python path (which is
                        # deliberately kept OFF this launch thread — see above).
                        if _wine_native:
                            _wsrv = shutil.which("wineserver")
                            if _wsrv:
                                _reg_cmds.append(shlex.join([_wsrv, "-k"])
                                                 + " >/dev/null 2>&1")
                        _script = "; ".join(_reg_cmds) + '; exec "$@"'
                        cmd = ["/bin/sh", "-c", _script, "sh", *cmd]
                if _tool_dpi_wrapped:
                    # Explicit about the compat-flag write, not just LogPixels —
                    # this was previously silent about whether AppCompatFlags
                    # fired at all, which made "scale still not working" reports
                    # impossible to diagnose from the log alone. Three distinct
                    # states are now visible: applied, skipped because this
                    # isn't a Wine launch, or skipped because no drive_c mapping
                    # was found for the exe. _dpi_how says which write path ran.
                    if _win_exe_path:
                        _NAGOLog.launch(
                            f"tool DPI       LogPixels={_tool_dpi}  "
                            f"HIGHDPIAWARE=applied ({_win_exe_path})  "
                            f"{_dpi_how}  (restored on exit)")
                    elif _wine_native:
                        _NAGOLog.launch(
                            f"tool DPI       LogPixels={_tool_dpi}  "
                            f"HIGHDPIAWARE=SKIPPED (no drive_c mapping resolved for "
                            f"{game.get('exe_path', '?')!r})  {_dpi_how}  (restored on exit)")
                    else:
                        _NAGOLog.launch(
                            f"tool DPI       LogPixels={_tool_dpi}  "
                            f"HIGHDPIAWARE=n/a (Proton runtime)  {_dpi_how}  (restored on exit)")

            # Set the working directory to the game's folder so it can find its own
            # data files (configs/assets sitting next to the exe).
            # Fallback chain — never leave a Proton/GOG game running in NAGO's own cwd:
            #   1. exe's parent dir if the exe resolves as a real file (the normal case)
            #   2. exe's parent dir if that directory exists, even when the exe file
            #      check is flaky (e.g. a drive mounted just after a path was saved,
            #      or a path with odd casing) — the data files live there regardless
            #   3. the Wine prefix dir as a last resort, so the game at least starts
            #      inside its own sandbox rather than NAGO's install dir
            # Native/Steam games are launched directly and keep cwd=None (correct).
            cwd = None
            if game["game_type"] != "steam":
                exe_path = Path(game.get("exe_path") or "")
                parent   = exe_path.parent
                if exe_path.exists() and exe_path.is_file():
                    cwd = str(parent)
                elif str(parent) not in ("", ".") and parent.is_dir():
                    cwd = str(parent)
                    _NAGOLog.launch(f"cwd fallback     exe not resolved as file; using parent dir: {cwd}")
                else:
                    _pfx_dir = locals().get("pfx")
                    if _pfx_dir and Path(_pfx_dir).is_dir():
                        cwd = str(_pfx_dir)
                        _NAGOLog.launch(f"cwd fallback     exe dir unavailable; using prefix dir: {cwd}")
                    else:
                        _NAGOLog.launch("cwd fallback     no valid dir found; launching with NAGO's cwd")

            # Apply environment variables: global first, then per-game on top.
            # Per-game always wins — it's applied second and overwrites globals.
            # Both layers respect NAGO_MANAGED_ENV — those vars are NAGO's domain
            # and cannot be overridden from either layer.
            # NAGO_MANAGED_ENV is module-level — see its definition for why
            # these are locked. Layer 1: global env vars (lowest priority).
            # Reserved keys are collected and reported alongside the per-game
            # ones below, rather than silently dropped (they used to vanish
            # with no feedback at all, so a reserved key typed into Settings
            # looked active forever).
            # Filtering lives in apply_user_env() so the auxiliary runners
            # (winetricks/winecfg, installer, Run File in Prefix) enforce the
            # exact same rule — they used to skip it entirely.
            # HOME= only reaches NW.js and native launches (see apply_user_env).
            _home_ok = _nwjs_active or (game["game_type"] == "native" and not _nwjs_fallback)
            # Per-game shader cache (_game_shader_cache_dir) — Mesa and NVIDIA.
            # NAGO's layer, so your own MESA_SHADER_CACHE_DIR still wins.
            # Opt-in (Settings); off = the shared cache Mesa uses by itself.
            if not game.get("is_tool") and _per_game_shader_cache_on():
                try:
                    _sc = _game_shader_cache_dir(game["id"])
                    _sc.mkdir(parents=True, exist_ok=True)
                    _auto_env.setdefault("MESA_SHADER_CACHE_DIR", str(_sc))
                    _auto_env.setdefault("__GL_SHADER_DISK_CACHE_PATH", str(_sc))
                    # umu's sandbox must see it: home is shared already; a
                    # cache dir elsewhere (XDG_CACHE_HOME on another mount)
                    # joins the share list the same way the game's own path does.
                    _scr = _filesystem_share_root(str(_sc))
                    if _scr and env.get("STEAM_COMPAT_LIBRARY_PATHS") is not None:
                        _have = env["STEAM_COMPAT_LIBRARY_PATHS"].split(":")
                        if _scr not in _have:
                            env["STEAM_COMPAT_LIBRARY_PATHS"] = ":".join(sorted(set(_have + [_scr])))
                    _NAGOLog.launch(f"shader cache     per game: {_sc}")
                except Exception as _e:
                    _NAGOLog.launch(f"shader cache     shared (couldn't make the per-game one: {_e})")
            # Layer 0: NAGO's own switches (lowest priority, Rule 12).
            apply_user_env(env, _auto_env, allow_home=_home_ok)
            for _k in sorted(set(global_env) | set(extra_env)):
                _yours = extra_env.get(_k, global_env.get(_k))
                if (_k in _auto_env and _k not in NAGO_MANAGED_ENV
                        and _auto_env[_k] != _yours):
                    _NAGOLog.launch(f"env            your {_k}={_yours} overrides "
                                    f"NAGO's {_auto_env[_k]}")
            _blocked_global = apply_user_env(env, global_env, allow_home=_home_ok)
            # Layer 2: per-game env vars (overrides globals)
            blocked = (apply_user_env(env, extra_env, allow_home=_home_ok)
                       if extra_env else [])
            _all_blocked = _blocked_global + [k for k in blocked if k not in _blocked_global]

            # Folders the game or its launcher can't write (owned by root, or
            # read-only): logged with the fix, nothing changed. prefix.py.
            if game["game_type"] in ("proton", "gog") and env.get("WINEPREFIX"):
                try:
                    _gexe = (game.get("exe_path") or "").strip()
                    log_locked_folders(env["WINEPREFIX"],
                                       str(Path(_gexe).parent) if _gexe else "")
                except Exception as _le:
                    _NAGOLog.launch(f"[warn] locked-folder check failed: {_le}")

            # OptiScaler, game-only: linked into the game's exe folder for this
            # run and taken out once the prefix is idle (optiscaler.py). The
            # override is merged in after your env layers so a WINEDLLOVERRIDES
            # you typed keeps its entries; one naming the same DLL wins.
            _opti_dll = (game.get("optiscaler_dll") or "").strip()
            _opti_route, _opti_why = (optiscaler_route() if _opti_dll else ("", ""))
            if (_opti_dll and _opti_route == "proton" and game["game_type"] in ("proton", "gog")
                    and not _nwjs_active):
                # Proton's own OptiScaler (Settings → Tools → Managed by
                # Proton, or the fallback while NAGO's isn't installed). Only
                # Proton's four names exist; As ASI and OptiPatcher are
                # NAGO-only. Vars you set yourself in Env win.
                _po = parse_opti_setting(_opti_dll)
                _pname = (_po["dll"] if _po["method"] == "dll"
                          and _po["dll"] in PROTON_OPTISCALER_NAMES else "dxgi.dll")
                env.setdefault("PROTON_USE_OPTISCALER", "1")
                env.setdefault("PROTON_OPTISCALER_NAME", _pname)
                _NAGOLog.launch(
                    ("[warn] optiscaler    " + _opti_why + " — using Proton's instead "
                     "(Settings → Tools to install NAGO's). " if _opti_why else
                     "optiscaler     managed by Proton. ")
                    + f"PROTON_USE_OPTISCALER=1 as {env['PROTON_OPTISCALER_NAME']}; "
                    "needs GE-Proton 11+ or Proton-CachyOS, and loads prefix-wide "
                    "(launchers too).")
                _skipped = [n for n, on in (
                    ("As ASI", _po["method"] == "asi"),
                    (f"{_po['dll']} (not in Proton's package)",
                     _po["method"] == "dll" and _po["dll"] not in PROTON_OPTISCALER_NAMES),
                    ("OptiPatcher", _po["patcher"])) if on]
                if _skipped:
                    _NAGOLog.launch("[warn] optiscaler    Proton's OptiScaler can't do: "
                                    + ", ".join(_skipped) + " — skipped.")
            elif (_opti_dll and game["game_type"] in ("proton", "gog")
                    and not _nwjs_active and env.get("WINEPREFIX")):
                _opti_res = optiscaler_deploy(game, _opti_dll, env["WINEPREFIX"])
                if _opti_res is not None:
                    _opti_gen = _opti_res["gen"]
                    # OptiScaler's DLL name, or the ASI loader's. Names your
                    # own WINEDLLOVERRIDES already covers are left as you set.
                    _wdo = env.get("WINEDLLOVERRIDES", "").strip()
                    _covered, _ = parse_dll_overrides(_wdo)
                    _add = [n for n in _opti_res["overrides"] if n.lower() not in _covered]
                    if _add:
                        # Into your first n,b group ("dinput8=n,b" →
                        # "dinput8,winmm=n,b"), else as a new group.
                        _groups = [g.strip() for g in _wdo.split(";") if g.strip()]
                        for _i, _g in enumerate(_groups):
                            _lhs, _eq, _mode = _g.partition("=")
                            if _eq and _mode.replace(" ", "").lower() == "n,b":
                                _groups[_i] = f"{_lhs.strip().rstrip(',')},{','.join(_add)}=n,b"
                                break
                        else:
                            _groups.append(",".join(_add) + "=n,b")
                        env["WINEDLLOVERRIDES"] = ";".join(_groups)
                    _NAGOLog.launch(f"optiscaler     WINEDLLOVERRIDES={env['WINEDLLOVERRIDES']}")
                    # umu's container must see the files the links point to.
                    _osr = _filesystem_share_root(str(OPTISCALER_HOME))
                    if _osr and env.get("STEAM_COMPAT_LIBRARY_PATHS") is not None:
                        _have = env["STEAM_COMPAT_LIBRARY_PATHS"].split(":")
                        if _osr not in _have:
                            env["STEAM_COMPAT_LIBRARY_PATHS"] = ":".join(sorted(set(_have + [_osr])))
                    # Waits for the prefix to go idle, so a failed start, a
                    # launcher hand-off and a normal exit all end the same way.
                    optiscaler_cleanup_when_idle(game["id"], env["WINEPREFIX"], _opti_gen)
            if "HOME" in _all_blocked:
                _NAGOLog.launch("env            HOME= ignored \u2014 only NW.js and native "
                                "launches use it; under Proton umu would fill it with a "
                                "second copy of its runtimes")
            if _all_blocked:
                self.status_message.emit(
                    f"Ignored {len(_all_blocked)} reserved env var(s): {', '.join(_all_blocked)}"
                )
            # An LC_ALL you set yourself (per-game or global) never reached a
            # Proton game: Proton's script drops LC_ALL unless HOST_LC_ALL is
            # set, then copies HOST_LC_ALL into it. Mirror it so your value
            # actually applies (Rule 12) — unless you set HOST_LC_ALL yourself,
            # which then stays in charge. Wins over the Japanese-locale
            # checkbox's HOST_LC_ALL, like any env var you set.
            if _is_proton_runtime:
                _user_game_env = self._parse_env_vars(game.get("env_vars", ""))
                _user_lc = (_user_game_env.get("LC_ALL") or global_env.get("LC_ALL") or "").strip()
                _user_host = (_user_game_env.get("HOST_LC_ALL")
                              or global_env.get("HOST_LC_ALL") or "").strip()
                if _user_lc and not _user_host and env.get("LC_ALL"):
                    env["HOST_LC_ALL"] = env["LC_ALL"]
                    _NAGOLog.launch(f"locale         HOST_LC_ALL={env['LC_ALL']} "
                                    f"(mirrored from your LC_ALL — Proton ignores LC_ALL alone)")

            # MangoHud checkbox only acts when checked — it force-enables
            # MANGOHUD, overriding global/per-game env vars. Unchecked means
            # "NAGO doesn't care": existing global/per-game MANGOHUD settings
            # (or none at all) apply normally. Steam-type games never reach
            # here with mangohud_enabled=1 (zeroed at save time).
            # NW.js entries skip it entirely — see _sync_mangohud_state:
            # the wrapper hangs nw, and the Vulkan layer alone draws nothing.
            # Gated on _nwjs_active, not use_nwjs, so a Proton fallback keeps
            # the user's MangoHud choice.
            # Switch off with an FPS cap set: MangoHud runs hidden, just for
            # the cap — unless you set MANGOHUD=0 yourself (Rule 12).
            _fps_limit = int(game.get("fps_limit", 0) or 0)
            _mh_user = (self._parse_env_vars(game.get("env_vars", "")).get("MANGOHUD")
                        or global_env.get("MANGOHUD") or "").strip()
            _mh_hidden = (game["game_type"] != "steam"
                          and not bool(game.get("mangohud_enabled", 0))
                          and _fps_limit > 0 and _mh_user != "0")
            _mh_on = (game["game_type"] != "steam"
                      and (bool(game.get("mangohud_enabled", 0)) or _mh_hidden))
            if _mh_on and _nwjs_active:
                _NAGOLog.launch("mangohud       skipped (not supported through NW.js)")
            if _mh_on and not _nwjs_active:
                env["MANGOHUD"] = "1"
                # FPS limit dropdown — see merge_mangohud_fps_limit() for why
                # this merges rather than overwrites MANGOHUD_CONFIG. Gated on
                # the same mangohud_enabled flag as the MANGOHUD=1 line above:
                # the dropdown is only interactable in the dialog while the
                # checkbox is checked, so this keeps launch behavior matching
                # what the UI actually let the user choose, even if a stale
                # selection sits in the DB from before the box was unchecked.
                if _fps_limit:
                    _mh_cycle, _mh_src = mangohud_fps_cycle(
                        game.get("exe_path", ""), game["game_type"],
                        env.get("MANGOHUD_CONFIGFILE", ""))
                    env["MANGOHUD_CONFIG"] = merge_mangohud_fps_limit(
                        env.get("MANGOHUD_CONFIG", ""), _fps_limit,
                        nago_fps_cycle(_mh_cycle))
                    _NAGOLog.launch(
                        f"mangohud fps   start {_fps_limit}, Shift+F1 cycle from "
                        + (_mh_src if _mh_cycle else "(no fps_limit list found — unlimited)")
                        + " + " + "+".join(str(v) for v in MANGOHUD_FPS_CYCLE_EXTRA))
                else:
                    _mh_cycle, _mh_src = mangohud_fps_cycle(
                        game.get("exe_path", ""), game["game_type"],
                        env.get("MANGOHUD_CONFIGFILE", ""))
                    _unc = mangohud_uncapped_config(env.get("MANGOHUD_CONFIG", ""), _mh_cycle)
                    if _unc != env.get("MANGOHUD_CONFIG", ""):
                        env["MANGOHUD_CONFIG"] = _unc
                        _NAGOLog.launch(f"mangohud fps   start unlimited (your list in {_mh_src} "
                                        f"starts at {_mh_cycle[0]}; Shift+F1 still cycles it)")
                if _mh_hidden:
                    env["MANGOHUD_CONFIG"] = mangohud_add_no_display(
                        env.get("MANGOHUD_CONFIG", ""))
                    _NAGOLog.launch("mangohud       HUD hidden (FPS cap only — Right Shift+F12 shows it)")
                # Windows games: keep the HUD off store launchers (Rockstar,
                # Ubisoft, …) that run in the same prefix as the game.
                if game["game_type"] in ("proton", "gog"):
                    env["MANGOHUD_CONFIG"] = mangohud_add_launcher_blacklist(
                        env.get("MANGOHUD_CONFIG", ""), game.get("exe_path", ""))
                    _NAGOLog.launch("mangohud       hidden on store launchers (Rockstar, Ubisoft, EA, …)")

            # AI upscaler forces XWayland (PROTON_ENABLE_WAYLAND=0) on Proton/GOG so it can
            # capture the game window. Apply it to env HERE — before the launch log is
            # written below — so the logged env-diff reflects what the game actually
            # receives, not the pre-override state. The full UPSCALER section further down
            # handles the capture worker/timer and its own logging.
            _upscale_enabled = bool(game.get("upscale_enabled", 0))
            _upscale_bin = (shutil.which("upscale")
                            if (_upscale_enabled and game["game_type"] != "steam") else "")
            if _upscale_bin and game["game_type"] in ("proton", "gog"):
                env["PROTON_ENABLE_WAYLAND"] = "0"
                # PROTON_USE_WAYLAND is a confirmed synonym of PROTON_ENABLE_WAYLAND
                # on GE-Proton (both map to the same "wayland" compat flag). This
                # line is not redundancy — it's the fix for a real bug: neither var
                # is in NAGO_MANAGED_ENV, so a per-game env field (or an inherited
                # shell var) setting PROTON_USE_WAYLAND=1 already passed the
                # apply_user_env() filter above and could still be sitting in `env`
                # at this point. GE's check_environment() applies whichever vars are
                # PRESENT in call order — ENABLE first, USE second — so a leftover
                # PROTON_USE_WAYLAND=1 would silently re-enable Wayland immediately
                # after this line thinks it forced XWayland, breaking the upscaler's
                # window capture with no visible error. Force both to 0 together.
                env["PROTON_USE_WAYLAND"] = "0"
            # Native games: the upscaler captures X11/XWayland windows only
            # (XShm/XDamage; native Wayland is "not planned" upstream). SDL3
            # opens a Wayland window by default, so ask SDL for X11 — under
            # both its SDL2 and SDL3 variable names. A value already in the
            # environment (per-game, global, or the session's own) wins, per
            # Rule 12 — and is called out in the log, since it may stop the
            # upscaler from seeing the game.
            _native_x11_note = ""
            if _upscale_bin and game["game_type"] == "native":
                _sdl_user = env.get("SDL_VIDEODRIVER") or env.get("SDL_VIDEO_DRIVER")
                if _sdl_user:
                    _native_x11_note = (f"SDL_VIDEODRIVER={_sdl_user} kept from your "
                                        f"environment (x11 needed for capture)")
                else:
                    env["SDL_VIDEODRIVER"] = "x11"
                    env["SDL_VIDEO_DRIVER"] = "x11"
                    _native_x11_note = "SDL_VIDEODRIVER=x11 injected (SDL games use XWayland)"

            # Gamescope — wrap the launch command when active.
            # Applied before the log write so the logged CMD shows the full command.
            # ── MangoHud command wrapper ───────────────────────────────────
            # MANGOHUD=1 above is NOT sufficient on its own. That variable is
            # the `enable_environment` of MangoHud's Vulkan implicit layer, so
            # the Vulkan loader picks it up when the game creates its instance
            # — Vulkan titles only. OpenGL has no layer system: it needs
            # LD_PRELOAD=libMangoHud.so, which is exactly what the `mangohud`
            # wrapper script sets up. Without this, the checkbox silently did
            # nothing for every OpenGL game (verified on hardware: `mangohud
            # <game>` showed the HUD, the checkbox alone did not).
            #
            # Prepended BEFORE the gamescope block below, which prepends its
            # own argv — so the final order is `gamescope … -- mangohud <game>`,
            # matching the Steam launch-option convention. Reversing them would
            # put the HUD on gamescope's own surface rather than the game's.
            #
            # Same gate as the MANGOHUD=1 line above so the checkbox drives
            # both. shutil.which tests for the WRAPPER, not for MangoHud being
            # installed — a Flatpak MangoHud has the Vulkan layer but no script
            # on PATH — hence the warning wording.
            #
            # Proton note: cmd starts with umu-run there, and the Steam Linux
            # Runtime sandbox may not resolve a host LD_PRELOAD inside the
            # container. If it doesn't, this is a harmless no-op — Proton games
            # already get the HUD through the Vulkan layer. The definite win is
            # native OpenGL.
            if _mh_on and not _nwjs_active:
                _mh_bin = shutil.which("mangohud")
                if _mh_bin:
                    cmd = [_mh_bin, *cmd]
                    _NAGOLog.launch(f"mangohud       wrapper ({_mh_bin})")
                else:
                    _NAGOLog.launch("[warn] mangohud wrapper not on PATH — "
                                    "Vulkan games still get the HUD via the implicit "
                                    "layer, OpenGL games won't")

            # Resolution is read from kscreen-doctor (physical pixels, correct under
            # fractional scaling). Falls back to 1920x1080 if detection fails.
            # When HDR is also on: adds --hdr-enabled if the installed gamescope
            # supports it (v3.13+). Older builds get a warning in the log and
            # the flag is dropped so they don't crash on launch.
            if _gamescope_active:
                _gs_bin = shutil.which("gamescope")  # already confirmed truthy via _gamescope_active
                _gs_w, _gs_h, _gs_r = prep["gamescope_res"] or (1920, 1080, 60)
                _gs_cmd = [_gs_bin, "-W", str(_gs_w), "-H", str(_gs_h), "-r", str(_gs_r), "-f"]
                if game.get("hdr_enabled") and not game.get("upscale_enabled"):
                    if prep["gamescope_hdr_ok"]:
                        _gs_cmd.append("--hdr-enabled")
                    else:
                        _NAGOLog.launch("[warn] installed gamescope doesn't support --hdr-enabled; HDR signalling skipped (upgrade to v3.13+)")
                _gs_cmd.append("--")
                cmd = _gs_cmd + cmd

            # Write stdout/stderr to a per-game log so users can debug failed launches.
            # Rotate so the last 3 launches are preserved (current + .1 + .2).
            log_path = self._game_log_path(game)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            self._rotate_log(log_path, keep=3)
            log_file = open(log_path, "w")

            # Write launch context to the top of the log: command, cwd, and every
            # env var that differs from the base system environment.  This makes it
            # easy to verify that per-game env vars (MANGOHUD, DXVK_HUD, etc.) are
            # actually being passed correctly, and to debug launch failures.
            log_file.write(f"=== NAGO launch: {game['name']} ===\n")
            log_file.write(f"CMD : {' '.join(str(a) for a in cmd)}\n")
            log_file.write(f"CWD : {cwd}\n")
            log_file.write("ENV (overrides / additions vs system environment):\n")
            for k, v in sorted(env.items()):
                if os.environ.get(k) != v:
                    log_file.write(f"  {k}={v}\n")
            log_file.write("=" * 40 + "\n\n")
            log_file.flush()

            # Write NAGO verbose launch log (in-memory, viewable in Logs page)
            _env_diff      = {k: v for k, v in env.items() if os.environ.get(k) != v}
            # The Proton actually launched — after any missing-build fallback.
            _launch_proton = (locals().get("proton")
                              or game.get("proton_path")
                              or self.config.get("default_proton", ""))
            _launch_prefix = locals().get("pfx", "")
            _launch_umu    = (locals().get("umu_bin", "") or "") if game["game_type"] not in ("native", "steam") else ""
            _launch_fix    = env.get("PROTONDB_FIX", "") or env.get("UMU_PROTONFIX", "")
            _log_launch(game, cmd, _env_diff, _launch_prefix,
                        _launch_umu, _launch_fix, _launch_proton,
                        gamescope_active=_gamescope_active,
                        gamescope_res=(_gs_w, _gs_h, _gs_r) if _gamescope_active else None,
                        hdr_tool=_hdr_tool_used,
                        hdr_capable=_hdr_capable_list,
                        hdr_switched=prep.get("hdr_switched"),
                        hdr_already_on=prep.get("hdr_already_on"),
                        share_paths=env.get("STEAM_COMPAT_LIBRARY_PATHS", ""),
                        prep_secs=(time.monotonic() - self._launch_clicked.pop(gid))
                                  if gid in self._launch_clicked else None)

            # ── AI Upscaler ────────────────────────────────────────────────
            # When enabled: inject PROTON_ENABLE_WAYLAND=0 for Proton/GOG games
            # (forces XWayland so the upscaler can capture the window), then fire
            # `upscale -t <window_title> -m <model>` in parallel.
            #
            # Window detection: _UpscalerLaunchWorker finds the game's window by
            # process (then by title words) and returns its exact title, which
            # handles games whose exe stem doesn't match the window title
            # (e.g. utaware-voice.exe titled "Utawarerumono").
            _upscale_enabled = bool(game.get("upscale_enabled", 0))
            if _upscale_enabled and game["game_type"] != "steam":
                _NAGOLog.launch("-" * 64)
                _NAGOLog.launch("UPSCALER")
                _NAGOLog.launch(f"  enabled        yes")
                _NAGOLog.launch(f"  binary         {_upscale_bin or '(not found)'}")
                if _upscale_bin:
                    # XWayland was already forced (PROTON_ENABLE_WAYLAND=0) above, before
                    # the launch log — upscaler can't capture native Wayland windows.
                    if game["game_type"] in ("proton", "gog"):
                        _NAGOLog.launch(f"  wayland        PROTON_ENABLE_WAYLAND=0 injected (XWayland forced)")
                    else:
                        _NAGOLog.launch(f"  wayland        {_native_x11_note}")
                    _upscale_model = game.get("upscale_model", "fast") or "fast"
                    _NAGOLog.launch(f"  model          {_upscale_model}")
                    _crop = _parse_upscale_crop(game.get("upscale_crop", ""))
                    _crop_args = [
                        f"--crop-{_side}={_px}"
                        for _side, _px in zip(("top", "bottom", "left", "right"), _crop)
                        if _px
                    ]
                    if _crop_args:
                        _NAGOLog.launch(
                            "  crop           "
                            + "  ".join(f"{_sd}={_px}" for _sd, _px in
                                        zip(("top", "bottom", "left", "right"), _crop) if _px))
                    _NAGOLog.launch(f"  status         looking for the game window "
                                    f"(every 0.5s, up to 90s)")

                    def _on_upscaler_ready(
                        _bin: str, _title: str, _model: str, _gid: int, _log_msg: str,
                        _self=self, _gname=game["name"], _crop_args=_crop_args,
                    ):
                        if _log_msg:
                            _NAGOLog.launch(_log_msg)
                        _self._upscaler_worker = None
                        if not _title:
                            return
                        # The game can end between the window being found and
                        # this slot running. Its exit cleanup has then already
                        # run, so an upscaler started now would never be
                        # stopped — and would latch onto any lookalike window.
                        if _gid not in _self._running_games:
                            _NAGOLog.launch("  status         game already exited — "
                                            "upscaler not started")
                            return
                        _cmd = [_bin, "-t", _title, "-m", _model, *_crop_args, "--quiet"]
                        # shlex.join quotes the title, so the logged line can be
                        # pasted into a terminal as-is.
                        _NAGOLog.launch(f"  command        {shlex.join(_cmd)}")
                        try:
                            _up_proc = subprocess.Popen(
                                _cmd,
                                env=env,
                                # --quiet leaves only errors; both streams
                                # go to one pipe, drained by the log pump.
                                stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT,
                                preexec_fn=_set_pdeathsig_sigterm,
                            )
                            _self._upscale_procs[_gid] = _up_proc
                            _NAGOLog.launch(f"  upscaler pid   {_up_proc.pid}")
                            threading.Thread(
                                target=_upscaler_log_pump,
                                args=(_up_proc, _gname),
                                daemon=True,
                            ).start()
                        except Exception as _e:
                            _NAGOLog.launch(f"  upscaler error {_e}")

                    _upscaler_worker = _UpscalerLaunchWorker(
                        _upscale_bin, _upscale_model, game, self._running_games,
                        prefix=(locals().get("pfx", "") or ""
                                if game["game_type"] in ("proton", "gog") else ""),
                        parent=self,
                    )
                    _upscaler_worker.ready.connect(_on_upscaler_ready)
                    _upscaler_worker.finished.connect(_upscaler_worker.deleteLater)
                    _upscaler_worker.start()
                    self._upscaler_worker = _upscaler_worker
                else:
                    _NAGOLog.launch(f"  status         SKIPPED — 'upscale' not found on PATH")
                    _NAGOLog.launch(f"                 install: pip install linux-rt-upscaler")

            # comet — GOG Galaxy Communication Service. Per-game opt-in
            # (use_comet), GOG-only. Started before the game so the service is
            # listening on 127.0.0.1:9977 by the time the Galaxy SDK probes it.
            #
            # Fail-soft: any problem emits a status message and the game still
            # launches. comet only adds online features, so a missing binary or
            # a stale sign-in must never block a single-player start.
            #
            # Tracked in _comet_procs (NOT _running_games — see that dict's
            # comment) and terminated by _stop_comet when the game exits.
            # comet's own --quit cannot be relied on: its idle check requires
            # ever_connected, which is only set once a client has actually
            # connected (comet main.rs:354/374).
            if prep.get("comet_ran"):
                _cm_proc, _cm_warn = prep.get("comet_proc"), prep.get("comet_warn", "")
                if _cm_warn:
                    self.status_message.emit(_cm_warn)
                    _NAGOLog.launch(f"  comet          {_cm_warn}")
                elif _cm_proc is not None:
                    # Already in _comet_procs — registered at the top of
                    # phase 2 so an aborted launch still stops it.
                    # Success needs a visible signal too. Without it, a working
                    # comet and an ignored checkbox look identical from the UI —
                    # only failures spoke, so silence was ambiguous.
                    self.status_message.emit("comet started — GOG online features active")
                    _NAGOLog.launch(f"  comet          started (pid {_cm_proc.pid}, tracked)")
                else:
                    # Not ours — a hand-run comet, or an orphan from a previous
                    # NAGO crash. Reused either way, but logged because an
                    # orphan's access token may be hours stale, which fails
                    # silently (no error surface in comet's protocol).
                    self.status_message.emit(
                        f"comet already running on port {COMET_PORT} — reusing it")
                    _NAGOLog.launch(
                        f"  comet          port {COMET_PORT} already held — reusing an "
                        f"untracked instance (may be stale)")

            # start_new_session=True puts this process (and everything gamescope/
            # umu/Proton/wine spawns under it, unless they explicitly detach like
            # wineserver does) into its own process group, separate from NAGO's.
            # Required for Force Terminate to safely killpg() the whole launch
            # tree — without this, the child shares NAGO's own process group and
            # a group-kill would take NAGO down with it.
            # stdin=DEVNULL — do not remove, and do not "improve" it by feeding
            # the child a newline instead.
            #
            # Without it the child inherits NAGO's own stdin. When NAGO is
            # started from a terminal (e.g. the konsole -e launcher entry) that
            # is a live pty, and any wrapper script ending in `read` parks on it
            # forever waiting for a keypress nobody will type. The game itself
            # has already exited by then — the shell fork-and-waits on it — but
            # Popen.poll() tracks the *script*, so the card stays Running and
            # only Force Terminate clears it. Severed Chains ships exactly this
            # (`read -p "Press enter to exit"` as the final line); it is a common
            # tail on native Linux game launchers, which assume a double-click
            # from a file manager where the terminal would otherwise vanish.
            #
            # DEVNULL makes any read return EOF immediately, so the script falls
            # off its own end and the normal exit path runs (playtime, auto
            # backup, post-exit cmd, card state). Note the side effect: `read`
            # returns non-zero at EOF, so a script under `set -e` — Severed
            # Chains again — exits 1 on a perfectly clean close and the launch
            # log reads "Exit code 1 (general error)". That is expected, not a
            # crash.
            #
            # Feeding a newline via stdin=PIPE would report 0 instead, but an
            # empty stdin only lets a `read` *fail*, whereas a newline lets it
            # *succeed* — which can push an unfamiliar script down a branch it
            # would otherwise have skipped. Honest exit codes are not worth that.
            # Nothing in the launch path reads stdin (verified: no `.stdin` or
            # `.communicate()` anywhere in NAGO, and every game already inherits
            # this pty today without hanging), so nothing loses anything here.
            proc = subprocess.Popen(cmd, env=env, cwd=cwd,
                                    stdin=subprocess.DEVNULL,
                                    stdout=log_file, stderr=subprocess.STDOUT,
                                    start_new_session=True)
            # Close our copy of the handle now that the child has its own dup'd fd.
            # The child keeps writing to the file fine; this just stops NAGO from
            # leaking a parent-side handle on every launch.
            try:
                log_file.close()
            except Exception:
                pass
            log_file = None  # mark as closed so the except handler skips it
            # Track only types where Popen represents the actual game lifetime.
            # The Steam-type Popen exits as soon as steam:// is handed off to Steam,
            # so we register it in _steam_watched and use registry.vdf polling instead.
            _post_cmd_base = (game.get("post_exit_cmd") or "").strip()

            # HDR restore is NOT glued into the post-exit cmd string. It's
            # held in self._hdr_games (shared _HDR_HOLDERS, gid → restore
            # cmd), claimed at the Play click and completed at the top of
            # this method, so the exit paths can defer the SDR restore while
            # another HDR game is still running. Steam entries are claimed
            # the same way; their exit folds the restore into the post-exit
            # shell (see _fire_steam_exit_post_cmd_async).
            if game["game_type"] == "steam":
                appid = (game.get("exe_path") or "").strip()
                if appid:
                    self._steam_watched[appid] = (
                        game["id"],
                        _post_cmd_base,
                        time.monotonic(),
                    )
                    self._session_starts[game["id"]] = time.monotonic()
                    _spawned = True
                    # Don't set_running yet — /proc scan will confirm when up.
            else:
                self._running_games[game["id"]] = (proc, _post_cmd_base, bool(game.get("auto_backup")))
                self._dx_arm(game, proc.pid)
                _t0 = self._launch_t0.pop(game["id"], None)
                if (_t0 is not None and game["game_type"] in ("proton", "gog")
                        and not _wine_native and not _nwjs_active):
                    self._launch_timing(game, proc, _t0)
                # Leftover-service watch (Proton/GOG only — the only paths with
                # a NAGO-owned Wine prefix). Opt-out per Rule 12: the entry's or
                # global NAGO_KEEP_SERVICES=1.
                if (game["game_type"] in ("proton", "gog") and locals().get("pfx")
                        and str(env.get("NAGO_KEEP_SERVICES", "")).strip().lower()
                        not in ("1", "true", "yes", "on")):
                    self._svc_watch[game["id"]] = {
                        "pfx": locals().get("pfx"), "name": game.get("name", ""),
                        "armed": False, "idle_since": None, "termed": None}
                if locals().get("_tool_dpi_wrapped"):
                    # _reg_bin (set at the tail of each launch branch above) —
                    # not umu_bin directly, which is undefined for System Wine
                    # launches and would restore against the wrong binary even
                    # where it does exist for a Proton launch that happens to
                    # follow a Wine one in the same session. Third element is
                    # the AppCompatFlags value name to delete — "" for Proton
                    # (never written there) or a Wine tool with no drive_c
                    # mapping resolved.
                    # 4th/5th elements: the prefix and this run's restore
                    # generation, for _restore_tool_dpi's direct user.reg undo.
                    self._tool_dpi_restore[game["id"]] = (
                        locals().get("_reg_bin", ""), env,
                        locals().get("_win_exe_path", ""),
                        locals().get("pfx", ""),
                        locals().get("_dpi_gen"))
                self._session_starts[game["id"]] = time.monotonic()
                _spawned = True
                if game["id"] in self._cards:
                    try:
                        self._cards[game["id"]].set_running(True)
                    except RuntimeError:
                        pass

            self.status_message.emit(f"Launched: {game['name']}  (log: {log_path.name})")
            # Both tracking inserts (_running_games / _steam_watched) happen in
            # the if/else above — (re)start the exit-poll here, once, for both.
            self._ensure_poll_running()
            self._notify_running()
            self.game_launched.emit(str(log_path))

            # Update last played
            con = None
            try:
                con = db_con()
                con.execute("UPDATE games SET last_played = datetime('now') WHERE id = ?", (game["id"],))
                con.commit()
            finally:
                if con is not None:
                    try:
                        con.close()
                    except Exception:
                        pass
        except Exception as e:
            import traceback as _tb
            _tb_str = _tb.format_exc()
            _game_name = game.get("name", "?") if isinstance(game, dict) else "?"
            _NAGOLog.launch("=" * 64)
            _NAGOLog.launch(f"LAUNCH ERROR  game={_game_name!r}")
            _NAGOLog.launch(f"  {e}")
            _NAGOLog.launch(_tb_str.strip())
            _NAGOLog.launch("=" * 64)
            # HDR restore and comet shutdown for this crash happen in the
            # finally block below, shared with every other abort path.
            # Also write to the per-game log file if it was opened before the crash
            _lf = locals().get("log_file")
            if _lf is not None:
                try:
                    _lf.write("\n[NAGO] Launch error: " + str(e) + "\n" + _tb_str)
                    _lf.flush()
                    _lf.close()
                except Exception:
                    pass
            if isinstance(e, FileNotFoundError):
                _exe = (game.get("exe_path") or "") if isinstance(game, dict) else ""
                _tn = UTIL_NOUN if (isinstance(game, dict) and game.get("is_tool")) else "Game"
                _user_msg = (
                    f"{_tn} executable not found:\n{_exe}\n\nCheck the path in Edit."
                    if _exe else
                    f"{_tn} executable not found. Check the path in Edit."
                )
            elif isinstance(e, PermissionError):
                _exe = (game.get("exe_path") or "") if isinstance(game, dict) else ""
                _user_msg = (
                    f"Permission denied — could not make executable runnable:\n{_exe}"
                    "\n\nTry: chmod +x \"<path>\" in a terminal."
                    if _exe else
                    "Permission denied launching the game executable.\n\nSee Game Log for details."
                )
            else:
                _user_msg = str(e) + "\n\nSee Game Log for details."
            NAGOMessageBox.critical(None, "Launch Error", _user_msg)
        finally:
            # Clear the phase-1 guard on every exit path — success, early
            # return (missing umu/steam/appid), or exception. From here the
            # game is either in _running_games/_steam_watched or not launching.
            self._launching_games.discard(gid)
            self._launch_clicked.pop(gid, None)
            if not _spawned:
                # Launch aborted after prep ran: put the display back (unless
                # another HDR game still needs it) and stop the comet started
                # for a game that will never connect to it. urgent=True —
                # nothing to sync, and comet's own --quit never fires without
                # a client having connected.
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

    def _auto_backup_game(self, gid: int) -> None:
        """
        Run find→backup silently after game exit.
        Shows a pill on the GameCard: "Backing up…" → "Saved ✓" or "Backup failed".
        No dialogs; no blocking the UI.
        """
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
            return
        finally:
            if con:
                try: con.close()
                except Exception: pass

        if not game:
            return

        def _set_pill(state: str) -> None:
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

        def _nothing_found(why: str) -> None:
            """Ludusavi had nothing to back up. Same fallback the Edit dialog
            uses — the stored manual paths — and otherwise a neutral pill: a
            game with no save yet is not a failed backup."""
            if _run_manual(why):
                return
            _set_pill("nosaves")
            _NAGOLog.session(
                f"[auto-backup] {why} for game {gid} '{game.get('name','')}' — "
                f"nothing backed up"
            )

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

        # Checked here, after the manual-copy branch above: a game with "Use
        # Ludusavi" off backs up by plain copy and doesn't need the binary
        # (the check used to sit at the top and skipped those too).
        if not find_ludusavi():
            if not _run_manual("ludusavi not installed"):
                _set_pill("failed")
                _NAGOLog.session(f"[auto-backup] skipped game {gid}: ludusavi not found")
            return

        stored_title = (game.get("ludusavi_title") or "").strip()
        game_for_find = dict(game, ludusavi_title=stored_title)

        find_worker = LudusaviFindWorker(game_for_find)

        def _on_resolved(titles: list) -> None:
            _cleanup(find_worker)
            if not titles:
                _nothing_found("no title resolved")
                return
            title = titles[0]
            bk_worker = LudusaviBackupWorker(game, title,
                                             backup_root=str(LUDUSAVI_AUTO_BACKUPS))

            def _on_done(summary: dict) -> None:
                _cleanup(bk_worker)
                if int(summary.get("fileCount", 0) or 0) < 1:
                    # ludusavi ran clean but copied nothing. This used to be
                    # written to the DB as a backup ("0 file(s)") and shown
                    # as "Saved ✓".
                    _nothing_found(f"ludusavi found no files for '{title}'")
                    return
                _write_auto_backup_db(gid, title, summary)
                _set_pill("success")
                _mb = summary.get("totalBytes", 0) / (1024 * 1024)
                _NAGOLog.session(
                    f"[auto-backup] success  game {gid} '{game.get('name','')}'  "
                    f"title='{title}'  "
                    f"files={summary.get('fileCount', 0)}  size={_mb:.2f} MB  "
                    f"path='{str(LUDUSAVI_AUTO_BACKUPS)}'"
                    + ("  (ludusavi reported some files FAILED)"
                       if summary.get("anyFailed") else "")
                )

            def _on_bk_failed(msg: str) -> None:
                _set_pill("failed")
                _NAGOLog.session(f"[auto-backup] backup failed game {gid}: {msg}")
                _cleanup(bk_worker)

            bk_worker.done.connect(_on_done)
            bk_worker.failed.connect(_on_bk_failed)
            bk_worker.finished.connect(bk_worker.deleteLater)
            bk_worker.start()
            self._auto_bk_workers.setdefault(gid, []).append(bk_worker)

        def _on_candidates(titles: list) -> None:
            _cleanup(find_worker)
            if not titles:
                # In the manifest, but no save resolved (not played yet).
                _nothing_found("no saves resolved")
                return
            # Ambiguous title — can't show picker during auto-backup. Stored
            # manual paths still get the saves out; otherwise it's a failure
            # the user has to resolve once from the Edit dialog.
            _NAGOLog.session(f"[auto-backup] ambiguous title for game {gid}: {titles}")
            if not _run_manual("ambiguous ludusavi title"):
                _set_pill("failed")

        def _on_find_failed(msg: str) -> None:
            _cleanup(find_worker)
            _NAGOLog.session(f"[auto-backup] find failed game {gid}: {msg}")
            # Genuine manifest-miss → auto-disable Use Ludusavi in the DB so the
            # next exit skips find entirely and goes straight to manual. Silent:
            # no dialog can open mid-exit, so the flipped state just shows next
            # time the backup card is opened. Skipped for exception/timeout
            # failures (find_miss stays False on those).
            if getattr(find_worker, "find_miss", False) and int(game.get("use_ludusavi", 1) or 0):
                try:
                    con3 = db_con()
                    con3.execute("UPDATE games SET use_ludusavi=0 WHERE id=?", (gid,))
                    con3.commit()
                    con3.close()
                    _NAGOLog.session(
                        f"[auto-backup] '{game.get('name','')}' has no ludusavi "
                        f"manifest entry — auto-disabled Use Ludusavi"
                    )
                except Exception as e:
                    _NAGOLog.session(
                        f"[auto-backup] use_ludusavi disable failed game {gid}: {e}"
                    )
            # This exit's saves still matter: use the manual paths now rather
            # than waiting for the next exit to pick them up.
            if not _run_manual("ludusavi find failed"):
                _set_pill("failed")

        find_worker.resolved.connect(_on_resolved)
        find_worker.candidates.connect(_on_candidates)
        find_worker.failed.connect(_on_find_failed)
        find_worker.finished.connect(find_worker.deleteLater)
        find_worker.start()
        self._auto_bk_workers.setdefault(gid, []).append(find_worker)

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
    def _launch_timing(self, game: dict, proc, t0: float) -> None:
        """Log where a Proton launch's time goes, from Play to the game's own
        process — the part the launcher and umu are responsible for (the
        game's loading after that is the game's). Stages come from the
        process tree: pressure-vessel coming up (pv-adverb / srt-bwrap /
        bwrap), Wine starting (a wine* process), the game itself (Wine names
        its process after the exe, cut to 15 characters). Polls 4x a second
        in a thread, only until the game is up (at most 3 minutes)."""
        exe = Path(game.get("exe_path", "") or "").name.lower()
        if not exe:
            return
        comm_want = exe[:15]
        t_spawn = time.monotonic()
        name = game.get("name", "") or exe

        def run():
            seen: dict = {}
            deadline = t_spawn + 180
            while time.monotonic() < deadline and "game" not in seen:
                if proc.poll() is not None:
                    break
                now = time.monotonic()
                for pid in _proc_tree_pids(proc.pid):
                    try:
                        with open(f"/proc/{pid}/comm", "rb") as f:
                            comm = f.read().strip().decode("utf-8", "replace").lower()
                    except OSError:
                        continue
                    if comm in ("pv-adverb", "srt-bwrap", "bwrap"):
                        seen.setdefault("container", now)
                    elif comm.startswith("wine"):
                        seen.setdefault("wine", now)
                    elif comm == comm_want and pid != proc.pid:
                        seen.setdefault("game", now)
                time.sleep(0.25)
            parts = [f"NAGO {t_spawn - t0:.1f}s"]
            last = t_spawn
            for key, label in (("container", "umu checks + setup"),
                               ("wine", "container start"), ("game", "Proton/Wine start")):
                if key in seen:
                    parts.append(f"{label} {seen[key] - last:.1f}s")
                    last = seen[key]
            if "game" in seen:
                msg = f"[launch time] {name}: game process up after {seen['game'] - t0:.1f}s ({' · '.join(parts)})"
            else:
                msg = f"[launch time] {name}: game process not seen ({' · '.join(parts)})"
            try:
                _NAGOLog.launch(msg)
                _NAGOLog.session(msg)
            except Exception:
                pass

        threading.Thread(target=run, name="nago-launch-time", daemon=True).start()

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
        from .launch import _find_proton_install_dir, _resolve_proton_from_umu_log  # late import: launch imports this module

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
                self._dx_finish(gid)
                self.game_exited.emit(gid)
                self._stop_comet(gid)
                # Tool DPI restore — delete LogPixels in a daemon thread (it
                # waits for the prefix to go idle, and its umu fallback takes
                # seconds; blocking the poll loop would freeze the UI).
                # _restore_tool_dpi swallows its own errors.
                _dpi_info = self._tool_dpi_restore.pop(gid, None)
                if _dpi_info:
                    threading.Thread(target=_restore_tool_dpi,
                                     args=_dpi_info, daemon=True).start()
                    _NAGOLog.launch(f"tool DPI       restore fired for game {gid}")
                # ── Accumulate playtime ───────────────────────────────────
                start = self._session_starts.get(gid)
                elapsed_min = self._flush_playtime(gid, final=True)
                _NAGOLog.launch("-" * 64)
                _NAGOLog.launch(f"EXIT  game_id={gid}")
                _exit_hint = ""
                if _exit_code is not None and _exit_code != 0:
                    _exit_hint = {
                        1:   " (general error)",
                        127: " (command not found)",
                        134: " (abort/assert)",
                        137: " (killed — OOM or SIGKILL)",
                        139: " (segfault)",
                        143: " (SIGTERM)",
                    }.get(_exit_code, " (non-zero)")
                _NAGOLog.launch(f"Exit code      {_exit_code if _exit_code is not None else '(unknown)'}{_exit_hint}")
                if start is not None:
                    _NAGOLog.launch(f"Session time   {elapsed_min} min")
                # Resolved Proton: read the build umu actually used back from the
                # per-game log (umu prints it at startup). This is the only place
                # the real build/path is known for the auto options, where NAGO
                # set no PROTONPATH and let umu resolve/download at runtime.
                con = None
                try:
                    con = db_con()
                    _row = con.execute(
                        "SELECT name, game_type, proton_path FROM games WHERE id=?", (gid,)
                    ).fetchone()
                    if _row and (_row[1] in ("proton", "gog")):
                        _glog = NAGO_HOME / "logs" / f"{slugify(_row[0])}_{gid}.log"
                        _build, _channel = _resolve_proton_from_umu_log(_glog)
                        if _build or _channel:
                            _via = f"  via {_channel}" if _channel else ""
                            _NAGOLog.launch(f"Proton resolved {_build or '(unknown build)'}{_via}")
                            _install = _find_proton_install_dir(_channel, _build)
                            if not _install:
                                # umu reports the build's display name, which can
                                # differ from its folder (CachyOS ships
                                # 'Proton-CachyOS Latest' in a '...-x86_64_v3'
                                # folder). When the entry (or the default) pins a
                                # real Proton folder, that folder is what ran.
                                _pp = (_row[2] or self.config.get("default_proton", "") or "").strip()
                                if _pp and _pp not in (UMU_DEFAULT_SENTINEL, "GE-Proton",
                                                       SYSTEM_WINE_SENTINEL):
                                    _ppd = Path(_pp)
                                    if _ppd.name == "proton":
                                        _ppd = _ppd.parent
                                    if _ppd.is_dir():
                                        _install = str(_ppd)
                            if _install:
                                _NAGOLog.launch(f"Proton dir     {_install}")
                            else:
                                _NAGOLog.launch("Proton dir     (umu-managed — not found on disk)")
                except Exception as e:
                    _NAGOLog.session(f"[warn] resolved-Proton read failed for game {gid}: {e}")
                finally:
                    if con is not None:
                        try:
                            con.close()
                        except Exception:
                            pass
                # ─────────────────────────────────────────────────────────
                if gid in self._cards:
                    try:
                        self._cards[gid].set_running(False)
                    except RuntimeError:
                        pass
                # Auto-backup — runs silently; pill on card shows result
                if do_auto_bk:
                    self._auto_backup_game(gid)
                if post_cmd:
                    try:
                        subprocess.Popen(post_cmd, shell=True,
                                         stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL)
                        _NAGOLog.launch(f"Post-exit cmd  started: {post_cmd}")
                    except Exception as e:
                        self.status_message.emit(f"Post-exit command failed: {e}")
                        _NAGOLog.launch(f"[error] Post-exit command failed: {e}  cmd={post_cmd}")
                # HDR restore — only when this was the LAST running HDR game,
                # and only what this launch (or a game that handed its restore
                # over) actually switched. See _release_hdr.
                _hdr_disable = self._release_hdr(gid)
                if _hdr_disable:
                    self._run_hdr_restore(_hdr_disable, "started (back to SDR)")
                # Kill upscaler if one was started for this game
                _up = self._upscale_procs.pop(gid, None)
                if _up is not None:
                    try:
                        _up.terminate()
                        _NAGOLog.launch(f"Upscaler terminated  pid={_up.pid}  game_id={gid}")
                    except Exception:
                        pass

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
            subprocess.Popen(["xdg-open", str(log_path)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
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
            game = dict(game, icon_path="")      # moved — the wipe must not see it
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

        if not int(game.get("use_ludusavi", 1) or 0) or not find_ludusavi():
            _nothing("ludusavi off or not installed")
            return
        fw = LudusaviFindWorker(dict(game, ludusavi_title=(game.get("ludusavi_title") or "").strip()))

        def _resolved(titles):
            if not titles:
                _nothing("ludusavi resolved no title")
                return
            bw = LudusaviBackupWorker(game, titles[0], backup_root=str(LUDUSAVI_AUTO_BACKUPS))

            def _bk_done(summary):
                if int(summary.get("fileCount", 0) or 0) < 1:
                    _nothing(f"ludusavi found no files for '{titles[0]}'")
                else:
                    _NAGOLog.session(f"[history] backed up {name} via ludusavi "
                                     f"({summary.get('fileCount', 0)} files)")
                    on_done("ok")
            bw.done.connect(_bk_done)
            bw.failed.connect(lambda m: (_NAGOLog.session(f"[history] ludusavi backup failed for {name}: {m}"),
                                         None if _manual() else on_done("failed")))
            _keep(bw)
            bw.start()

        fw.resolved.connect(_resolved)
        def _failed(why: str):
            # ludusavi knows something here but couldn't back it up: the
            # stored save paths, or count it as failed so the prefix is kept.
            _NAGOLog.session(f"[history] {name}: {why}")
            if not _manual():
                on_done("failed")

        def _candidates(titles):
            if not titles:
                _nothing("in ludusavi's manifest, no saves found")
            else:
                _failed(f"ambiguous ludusavi title {titles}")

        def _find_failed(msg):
            if getattr(fw, "find_miss", False):
                _nothing("not in ludusavi's manifest")
            else:
                _failed(f"ludusavi find failed: {msg}")
        fw.candidates.connect(_candidates)
        fw.failed.connect(_find_failed)
        _keep(fw)
        fw.start()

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
            # Stuck before the game process exists (pre-launch command or a
            # display probe hanging in the prep worker). There is nothing to
            # kill, so cancel the launch: detach the worker so a late result
            # can't start the game, clear the guard so Play works again, and
            # undo whatever prep already did when (if) it reports back.
            if gid in self._launching_games:
                _w = self._launch_prep_workers.pop(gid, None)
                if _w is not None:
                    try:
                        _w.ready.disconnect(self._launch_game_phase2)
                    except Exception:
                        pass
                    try:
                        _w.ready.connect(self._discard_cancelled_prep)
                    except Exception:
                        pass
                self._launching_games.discard(gid)
                self._launch_clicked.pop(gid, None)
                _restore = self._release_hdr(gid, "launch cancelled")
                if _restore:
                    self._run_hdr_restore(_restore, "launch cancelled — back to SDR")
                _NAGOLog.session(f"[force-terminate] {gname}: launch cancelled during prep")
                self.status_message.emit(f"Launch cancelled: {gname}")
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

        cwd = str(Path(exe_path).parent)
        worker = _RunInPrefixWorker(umu_bin, exe_path, env, cwd,
                                    native_wine=_runner["native_wine"])
        exe_name = Path(exe_path).name
        card = self._cards.get(gid)

        def _clear_running():
            self._prefix_run_workers.pop(gid, None)
            if card is not None:
                card.set_prefix_running(False)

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

        con = db_con()
        try:
            if cat_id is None:
                for pos, gid in enumerate(new_order):
                    con.execute("UPDATE games SET sort_pos=? WHERE id=?", (pos, gid))
            else:
                for pos, gid in enumerate(new_order):
                    con.execute(
                        "UPDATE game_categories SET sort_pos=? WHERE game_id=? AND category_id=?",
                        (pos, gid, cat_id)
                    )
            con.commit()
        finally:
            con.close()

        # Update in-memory order
        id_to_game = {g["id"]: g for g in self._games}
        self._games[:] = [id_to_game[gid] for gid in new_order]

        if cat_id is None:
            id_to_all = {g["id"]: g for g in self._all_games}
            for pos, gid in enumerate(new_order):
                if gid in id_to_all:
                    id_to_all[gid]["sort_pos"] = pos
            self._all_games.sort(key=lambda g: g.get("sort_pos", 0))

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
