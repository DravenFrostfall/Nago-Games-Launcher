"""MainWindow, the top-level window."""

import threading
import time
from pathlib import Path

from PyQt6.QtCore import QEvent, QPoint, QSize, Qt, QTimer
from PyQt6.QtGui import QAction, QColor, QCursor, QIcon, QMouseEvent, QPixmap
from PyQt6.QtWidgets import (
    QApplication, QComboBox, QDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QMainWindow, QMenu, QMessageBox, QPushButton, QScrollArea, QSizePolicy,
    QSplitter, QStackedWidget, QSystemTrayIcon, QVBoxLayout, QWidget,
)

from .licenses import ensure_tool_licenses
from .wine_reg import restore_stale_dpi
from .common import (
    APP_NAME, ART_PATH, build_display, UTIL_NOUN, UTIL_NOUN_PLURAL, VERSION,
)
from .logs import _NAGOLog, _prefix_run_bridge, _winetricks_bridge
from .db import (
    db_add_category, db_con, db_delete_category, db_get_categories,
    db_get_game_categories, db_rename_category, db_set_game_categories, init_db,
    load_config, merge_save_config, steam_playtime_for_appid,
)
from .gog import sweep_orphan_comets
from .assets import LOGO_PATH
from .theme import (
    _apply_stylesheet, _current_theme, _set_card_style_flags, _t, _tint,
    DARK_TOKENS, DEFAULT_ACCENT, DEFAULT_ACCENT2, LIGHT_TOKENS,
)
from .icons import (
    _ICON_DEFAULT_DARK, _ICON_DEFAULT_LIGHT, ph_icon, refresh_ph_icons, store_icon,
)
from .widgets_base import _HairLine, _NAGODialog, NAGOCheckBox, NAGOMessageBox
from .menus import _make_menu_row, _menu_stylesheet
from .prefix import (
    _live_prefix_claims, _norm_prefix_path, _path_within, _prefix_folder_slug,
    _prefix_is_claimed, _since_launch_ms, _trash_or_delete_path, derive_prefix_path,
    get_prefixes_root, resolve_prefix, slugify,
)
from .keepawake import _ControllerKeepAwake
from .removal import (
    _archive_store_key, _containing_prefix, _identity, history_cats_to_game,
    history_find_library_match, history_icon_to_game, history_saves_to_game,
    restore_from_history, remap_saved_paths,
)
from .art_workers import _prune_thumb_cache
from .cards import _CatDropContainer, _RunDot, _RunDotPlacer, DraggableCategoryButton
from .install_detect import _remap_prefix_path
from .game_dialog import GameDialog
from .settings_page import SettingsPage
from .library_page import DragBar, LibraryPage
from .launch import _log_session_info, PrefixStats
from .pages import HistoryPage, LogsPage, SettingsDialog
from . import theme  # live settings: read as theme.NAME so changes are seen
from . import tooltips as tips


# ── Main Window ────────────────────────────────────────────────────────────────

# The tray menu is drawn by the desktop, which sets the icon-to-text gap
# itself (KDE's is tight). A leading en space is the one gap every desktop
# shows the same way.
_TRAY_GAP = "\u2002"


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.config = load_config()
        init_db()
        # Defer session logging until after window shows — get_umu_version()
        # runs a subprocess and would block startup if called synchronously
        QTimer.singleShot(0, lambda: _log_session_info(self.config))
        self.setWindowTitle(APP_NAME)
        # Use the bundled NAGO logo as the window icon (taskbar / dock / Alt-Tab)
        if LOGO_PATH.exists():
            self.setWindowIcon(QIcon(str(LOGO_PATH)))
        # Minimum size of 1010x695 in logical points. Clamp to the available
        # screen size so the window stays usable on small / high-DPI displays
        # (e.g. 1920x1080 at 200% scale = 960x540 logical points).
        screen = QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            min_w = min(1010, max(640, avail.width()  - 40))
            min_h = min(695,  max(480, avail.height() - 80))
        else:
            min_w, min_h = 1010, 695
        self.setMinimumSize(min_w, min_h)
        # Restore saved window geometry, or use defaults. Wrapped in try/except so a
        # corrupted config.json (non-numeric width/height/x/y from a hand-edit or a
        # partial write) can never lock the user out — we silently fall back to defaults.
        win_cfg = self.config.get("window", {})
        try:
            w = max(int(win_cfg.get("width",  1280)), min_w)
            h = max(int(win_cfg.get("height", 800)),  min_h)
            self.resize(w, h)
            if "x" in win_cfg and "y" in win_cfg:
                self.move(int(win_cfg["x"]), int(win_cfg["y"]))
        except (ValueError, TypeError) as e:
            _NAGOLog.session(f"[warn] bad window geometry in config, using defaults: {e}")
            self.resize(1280, 800)
        if win_cfg.get("maximized"):
            QTimer.singleShot(0, self.showMaximized)
        # Frameless window with custom controls
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Window)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        # Drag / resize state
        self._resize_margin = 6
        self._force_quit = False   # set by _tray_quit to bypass tray-intercept in closeEvent
        self._confirmed_quit = False  # set when user clicks "Quit Anyway" in running-games dialog
        self.setMouseTracking(True)
        self._build()
        self._restore_last_view()
        self._install_edge_filter()
        self._setup_tray()
        ensure_tool_licenses()      # any installed tool's missing license
        restore_stale_dpi()         # DPI a crash left scaled (no-op without the file)

    def _setup_tray(self):
        """Create system tray icon. Used by both tray-on-close and tray-on-game-run."""
        self._tray = QSystemTrayIcon(self)
        if LOGO_PATH.exists():
            self._tray.setIcon(QIcon(str(LOGO_PATH)))
        else:
            self._tray.setIcon(self.windowIcon())
        self._tray.setToolTip(APP_NAME)

        # Structure: [recent games] | sep | Show NAGO | Quit
        # Recent games are inserted at the top on demand via aboutToShow.
        tray_menu = QMenu()
        show_act = tray_menu.addAction(_TRAY_GAP + "Show NAGO")
        if LOGO_PATH.exists():
            show_act.setIcon(QIcon(str(LOGO_PATH)))
        show_act.triggered.connect(self._tray_restore)
        quit_act = tray_menu.addAction(_TRAY_GAP + "Quit")
        # Neutral grey: the desktop draws this menu, light or dark.
        quit_act.setIcon(ph_icon("sign-out", 16, "#a1a1aa"))
        quit_act.triggered.connect(self._tray_quit)

        self._tray_menu = tray_menu
        self._tray_recent_actions = []
        tray_menu.aboutToShow.connect(self._populate_tray_recent)
        self._tray.setContextMenu(tray_menu)
        self._tray.activated.connect(self._on_tray_activated)

    def _raise_window(self):
        """Bring window to front — called when a second instance is launched."""
        if self.isHidden():
            self._tray_restore()
        else:
            self.showNormal()
            self.activateWindow()
            self.raise_()

    def _tray_restore(self):
        self._hidden_for_game = False
        self._tray.hide()
        self.showNormal()
        self.activateWindow()
        self.raise_()

    def _maybe_show_after_game(self):
        """Settings → System tray → Show on game exit: NAGO hid itself when a
        game started (Hide on launch); bring it back once no game is left
        running. Never pops up a window the user hid some other way."""
        if not getattr(self, "_hidden_for_game", False) or self.isVisible():
            return
        if not (self.config.get("tray_on_game_run", False)
                and self.config.get("tray_show_on_exit", True)):
            return
        for _pg in (self.library_page, self.tools_page):
            if getattr(_pg, "_running_games", None) or getattr(_pg, "_steam_watched", None):
                return
        self._tray_restore()

    def _tray_quit(self):
        # _force_quit bypasses the tray-intercept in closeEvent but NOT the
        # running-games guard — that check ignores _force_quit intentionally.
        self._force_quit = True
        self._tray.hide()
        self.close()

    def _on_tray_activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger,
                      QSystemTrayIcon.ActivationReason.DoubleClick):
            self._tray_restore()

    @staticmethod
    def _tray_game_icon(game: dict) -> QIcon:
        """The game's own icon (Artwork), or a plain controller so the
        list lines up when it has none."""
        p = (game.get("icon_path") or "").strip()
        if p and Path(p).is_file():
            ic = QIcon(p)
            if not ic.isNull():
                return ic
        return ph_icon("game-controller", 16, "#a1a1aa")

    def _populate_tray_recent(self):
        """Rebuild the 5 most-recently-played game entries in the tray menu.
        Separator is added dynamically so it only appears when there are games."""
        # Remove previous recent actions + separator
        for act in self._tray_recent_actions:
            self._tray_menu.removeAction(act)
        self._tray_recent_actions = []

        try:
            con = db_con()
            cols_desc = [d[0] for d in con.execute("SELECT * FROM games LIMIT 0").description]
            rows = con.execute(
                "SELECT * FROM games WHERE last_played IS NOT NULL AND is_tool=0 "
                "ORDER BY last_played DESC LIMIT 5"
            ).fetchall()
            con.close()
        except Exception as e:
            _NAGOLog.session(f"[warn] _populate_tray_recent: DB read failed: {e}")
            return
        # Find Show NAGO action to insert before it.
        show_act = next((a for a in self._tray_menu.actions()
                         if a.text() == _TRAY_GAP + "Show NAGO"), None)
        if show_act is None:
            return

        # Insert separator first (will sit just above Show NAGO)
        sep = QAction(self._tray_menu)
        sep.setSeparator(True)
        self._tray_menu.insertAction(show_act, sep)
        self._tray_recent_actions.append(sep)

        # Insert recent games above the separator, newest first
        for row in rows:
            game = dict(zip(cols_desc, row))
            act = QAction(_TRAY_GAP + game["name"], self._tray_menu)
            act.setIcon(self._tray_game_icon(game))
            act.triggered.connect(lambda checked, g=game: self._tray_launch(g))
            self._tray_menu.insertAction(sep, act)
            self._tray_recent_actions.insert(0, act)

    def _on_game_launched(self, log_path: str):
        """Called when a game process starts."""
        self.logs_page.set_log_file(log_path)
        _ka = getattr(self, "_keepawake", None)
        if _ka is not None:
            _ka.wake()
        if self.config.get("tray_on_game_run", False):
            if self.isVisible():
                self._hidden_for_game = True     # Show on game exit brings it back
            self.hide()
            self._tray.show()

    def _tray_launch(self, game: dict):
        """Launch a game from the tray menu using the existing launch path.
        Only restore the window if tray_on_game_run is off — otherwise stay
        minimized, the launch hook will keep the tray visible."""
        if not self.config.get("tray_on_game_run", False):
            self._tray_restore()
        self.library_page._launch_game(game)

    def closeEvent(self, event):
        # ── Running games guard ───────────────────────────────────────────────
        # Collect names of any games currently tracked as running.
        running_names = []
        lp = self.library_page
        for gid in lp._running_games:
            card = lp._cards.get(gid)
            name = card.game["name"] if card else f"Game #{gid}"
            running_names.append(name)
        for appid, entry in lp._steam_watched.items():
            gid  = entry[0]
            card = lp._cards.get(gid)
            name = card.game["name"] if card else f"Steam #{appid}"
            if name not in running_names:
                running_names.append(name)

        if running_names and not self._confirmed_quit \
                and not (self.config.get("tray_on_close", False) and not self._force_quit):
            game_list = "\n".join(f"  • {n}" for n in running_names)
            plural = "a game is" if len(running_names) == 1 else "games are"
            msg = (f"The following {plural} still running:\n\n"
                   f"{game_list}\n\n"
                   f"Playtime so far is saved. Quitting now stops "
                   f"tracking and skips post-exit commands.")
            dlg = NAGOMessageBox(
                "warning", "Game still running", msg, self,
                buttons=("Cancel", "Quit Anyway"), default_button="Cancel"
            )
            dlg.exec()
            if dlg.result_label() != "Quit Anyway":
                self._force_quit = False   # reset so next close attempt works normally
                # If we came from the tray, restore the icon — it was hidden in _tray_quit
                if self._tray and not self._tray.isVisible():
                    self._tray.show()
                event.ignore()
                return
            self._confirmed_quit = True

        # ── Tray on close ─────────────────────────────────────────────────────
        # _force_quit is set by _tray_quit — skip tray intercept so save runs.
        if self.config.get("tray_on_close", False) and not self._force_quit:
            event.ignore()
            self.hide()
            self._tray.show()
            return

        # Sessions still open are closed here: the games keep running but NAGO
        # won't see them exit, and this time used to be dropped entirely.
        try:
            lp.flush_all_playtime(final=True)
        except Exception as e:
            _NAGOLog.session(f"[warn] playtime flush on quit failed: {e}")

        # ── 0. Terminate tracked comet processes ─────────────────────────────
        # comet is spawned with start_new_session=True, so it survives NAGO's
        # own exit. Its --quit flag cannot be relied on to collect it (see
        # _comet_procs), so every tracked instance is terminated here. Games
        # themselves are deliberately NOT killed — the user was warned and
        # chose to quit anyway; comet is NAGO's own helper process, not theirs.
        try:
            for _gid in list(lp._comet_procs.keys()):
                lp._stop_comet(_gid, urgent=True)
        except Exception:
            pass
        # Safety net for anything that escaped tracking — a launch that threw
        # after spawn, or a stale dict entry. Scoped to COMET_BIN by resolved
        # path, so Heroic's or a hand-run comet is never touched.
        try:
            sweep_orphan_comets()
        except Exception:
            pass

        # ── 1. Stop all timers unconditionally ────────────────────────────────
        for owner in (self, self.library_page, getattr(self, "_settings_page_obj", None)):
            for attr in ("_poll_timer",):
                t = getattr(owner, attr, None)
                if t is not None:
                    try:
                        t.stop()
                    except Exception:
                        pass

        # Stop the Logs page file watcher so a late fileChanged can't fire into
        # a widget mid-teardown (same SIP use-after-free class as the workers).
        try:
            self.logs_page._stop_watcher()
        except Exception:
            pass

        # ── 2. Disconnect + stop all background QThreads ──────────────────────
        # This prevents signals firing into widgets that are being deleted,
        # which is a primary cause of SIP use-after-free crashes on shutdown.
        all_worker_attrs = (
            "_umu_check_worker", "_umu_worker",
            "_worker", "_cworker", "_dw", "_tw", "_steam_pt_worker",
            "_umu_ver_worker", "_wt_worker", "_lud_worker",
            "_upscaler_worker", "_winetricks_worker", "_run_in_prefix_worker",
            "_comet_worker", "_comet_check_worker", "_gog_worker",
            "_opti_worker", "_opti_check_worker", "_patcher_worker", "_patcher_check_worker",
        )
        for owner in (getattr(self, "_settings_page_obj", None), self.library_page):
            if owner is None:
                continue
            for attr in all_worker_attrs:
                w = getattr(owner, attr, None)
                if w is None:
                    continue
                try:
                    w.disconnect()
                except Exception:
                    pass
                try:
                    if w.isRunning():
                        w.quit()
                        if not w.wait(800):
                            w.terminate()
                            w.wait(200)
                except Exception:
                    pass

        # Persist window geometry
        was_max = self.isMaximized()
        # When maximized, save the *normal* geometry so restore works on next launch
        geo = self.normalGeometry() if was_max else self.geometry()
        # Merge-save ONLY the window key — self.config is a snapshot that may
        # be older than what workers/dialogs wrote during this session. Saving
        # it wholesale reverts their keys (umu_version, last_browse_dir, ...).
        # See merge_save_config(). Refresh self.config so it stays consistent.
        self.config = merge_save_config({"window": {
            "x":             geo.x(),
            "y":             geo.y(),
            "width":         geo.width(),
            "height":        geo.height(),
            "maximized":     was_max,
        }})
        super().closeEvent(event)

    def _build(self):
        # Outer wrapper for translucent rounded window
        outer = QWidget()
        outer.setMouseTracking(True)
        outer_layout = QVBoxLayout(outer)
        outer_layout.setContentsMargins(0, 0, 0, 0)
        outer_layout.setSpacing(0)
        self.setCentralWidget(outer)

        root = QWidget()
        root.setObjectName("root")
        root.setMouseTracking(True)
        outer_layout.addWidget(root)
        main_h = QHBoxLayout(root)
        main_h.setContentsMargins(0, 0, 0, 0)
        main_h.setSpacing(0)

        # ── Sidebar ──────────────────────────────────────────────────────────
        sidebar = QWidget()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(180)
        self._sidebar_layout = QVBoxLayout(sidebar)
        self._sidebar_layout.setContentsMargins(0, 8, 10, 8)
        self._sidebar_layout.setSpacing(2)

        # Logo: bundled NAGO logo image + "Launcher" text beside it.
        # HiDPI-aware: render at device-pixel size (logical * DPR), then mark the
        # resulting pixmap with setDevicePixelRatio so Qt knows the bitmap is
        # already at the screen's pixel density and skips the upscale that would
        # otherwise blur it on fractional-scale displays (e.g. 1.25x, 1.5x).
        logo_row = QWidget()
        lr = QHBoxLayout(logo_row)
        lr.setContentsMargins(14, 10, 0, 16)
        lr.setSpacing(10)
        if LOGO_PATH.exists():
            # Resolve DPR from the screen if available; fall back to 1.0.
            _screen = QApplication.primaryScreen()
            _dpr = _screen.devicePixelRatio() if _screen is not None else 1.0
            logo_pix = QPixmap(str(LOGO_PATH))
            scaled = logo_pix.scaled(
                int(48 * _dpr), int(48 * _dpr),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation
            )
            scaled.setDevicePixelRatio(_dpr)
            logo_img = QLabel()
            logo_img.setPixmap(scaled)
            logo_img.setFixedSize(56, 56)
            logo_img.setAlignment(Qt.AlignmentFlag.AlignCenter)
            logo_img.setObjectName("transparentBg")
            lr.addWidget(logo_img)
        logo_text_col = QWidget()
        logo_text_col.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        logo_text_v = QVBoxLayout(logo_text_col)
        logo_text_v.setContentsMargins(0, 0, 0, 0)
        logo_text_v.setSpacing(0)
        self._logo_nago = QLabel("NAGO")
        self._logo_nago.setObjectName("logoNago")
        self._logo_sub = QLabel("Launcher")
        self._logo_sub.setObjectName("logoSub")
        logo_nago = self._logo_nago
        logo_sub  = self._logo_sub
        logo_text_v.addWidget(logo_nago)
        logo_text_v.addWidget(logo_sub)
        lr.addWidget(logo_text_col, 0, Qt.AlignmentFlag.AlignBottom)
        lr.addStretch()
        self._sidebar_layout.addWidget(logo_row)

        # Nav container: restores 10px left indent for all items below the logo.
        # sidebar_layout left margin is 0 so the logo can sit at 6px; nav content
        # stays visually unchanged at 10px from the sidebar edge.
        _nav_w = QWidget()
        _nav_w.setObjectName("transparentBg")
        _nav_layout = QVBoxLayout(_nav_w)
        _nav_layout.setContentsMargins(10, 0, 0, 0)
        _nav_layout.setSpacing(2)

        # ── Navigation section ────────────────────────────────────────────────
        # setAutoExclusive groups sibling checkable buttons into a radio-style
        # cluster — clicking a checked button no longer un-checks it (Qt's
        # default), which prevents the flicker from click→uncheck→handler-recheck.
        self.btn_library  = self._sidebar_btn("Library")
        self.btn_library.setIcon(ph_icon("stack", 20))
        self.btn_library.setCheckable(True)
        self.btn_library.setAutoExclusive(True)
        _nav_layout.addWidget(self.btn_library)
        self.btn_library.clicked.connect(self._show_library)

        # Tools — top-level peer of Library. Same card grid, fed by is_tool=1
        # (Windows launchers/mod managers running in their own Wine prefix).
        # Shares the auto-exclusive nav cluster so it radio-groups with Library
        # and Settings.
        self.btn_tools = self._sidebar_btn(UTIL_NOUN_PLURAL)
        # 'wrench' is in the embedded Phosphor subset; 'toolbox' is not (would
        # render blank without re-subsetting the font). Wrench reads clearly as
        # Tools and keeps a distinct silhouette from Library(stack)/Settings(gear).
        self.btn_tools.setIcon(ph_icon("toolbox", 20))
        self.btn_tools.setCheckable(True)
        self.btn_tools.setAutoExclusive(True)
        _nav_layout.addWidget(self.btn_tools)
        self.btn_tools.clicked.connect(self._show_tools)

        # History — games moved out of the Library (HistoryPage).
        self.btn_history = self._sidebar_btn("History")
        self.btn_history.setIcon(ph_icon("clock", 20))
        self.btn_history.setCheckable(True)
        self.btn_history.setAutoExclusive(True)
        _nav_layout.addWidget(self.btn_history)
        self.btn_history.clicked.connect(self._show_history)
        for _b in (self.btn_library, self.btn_tools, self.btn_history):
            _b.toggled.connect(self._sync_nav_dim_icons)

        # ── Separator ────────────────────────────────────────────────────────
        sep = _HairLine()
        sep.setObjectName("sideSeparator")
        _nav_layout.addWidget(sep)

        # ── Categories section ────────────────────────────────────────────────
        # Scroll area for category buttons (in case there are many)
        self._cat_scroll = QScrollArea()
        self._cat_scroll.setWidgetResizable(True)
        self._cat_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._cat_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._cat_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._cat_scroll.setObjectName("transparentBg")
        self._cat_container = _CatDropContainer()
        self._cat_container.setObjectName("transparentBg")
        self._cat_container.set_accent(self.config.get("accent_color", DEFAULT_ACCENT))
        self._cat_container.reorder_requested.connect(self._reorder_categories)
        self._cat_vbox = QVBoxLayout(self._cat_container)
        self._cat_vbox.setContentsMargins(0, 0, 0, 0)
        self._cat_vbox.setSpacing(2)
        self._cat_scroll.setWidget(self._cat_container)
        _nav_layout.addWidget(self._cat_scroll, 1)

        self._cat_vbox.addStretch()

        # New Category — a "+" centred just above the version rule. The
        # button spans the full sidebar row, so hover highlight and click
        # target match the category rows above instead of a small square.
        self._add_cat_btn = QPushButton()
        self._add_cat_btn.setIcon(ph_icon("plus", 20))
        self._add_cat_btn.setObjectName("addCatBtn")
        self._add_cat_btn.setStyleSheet("QPushButton#addCatBtn { text-align: center; }")
        self._add_cat_btn.setFixedHeight(34)
        self._add_cat_btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._add_cat_btn.setToolTip(tips.NEW_CATEGORY)
        self._add_cat_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self._add_cat_btn.clicked.connect(self._add_category)
        _nav_layout.addWidget(self._add_cat_btn)
        self._style_secondary_nav()


        # Version — two lines (version on top, build below) so it can't clip
        # against the 190px usable sidebar width regardless of font/locale.
        # WordWrap is also enabled as a belt-and-braces fallback.
        self._ver_lbl = QLabel(f"v{VERSION}\n{build_display()}")
        self._ver_lbl.setObjectName("sidebarVersion")
        self._ver_lbl.setWordWrap(True)
        self._ver_lbl.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        _nav_layout.addWidget(self._ver_lbl)
        self._sidebar_layout.addWidget(_nav_w, 1)

        main_h.addWidget(sidebar)

        # Track which category button is active
        self._cat_buttons: dict[int, QPushButton] = {}
        self._active_cat_id: int = None

        # Populate categories
        self._rebuild_cat_buttons()

        # ── Right side ────────────────────────────────────────────────────────
        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        rv.setSpacing(0)

        # Top bar (also acts as title bar / drag handle)
        topbar = DragBar(self)
        topbar.setObjectName("topbar")
        # DragBar is a plain QWidget subclass, which ignores QSS backgrounds
        # and borders unless asked — so the qss rule's bottom border (the
        # line between the bar and the cards) never painted.
        topbar.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        topbar.setFixedHeight(60)
        self._topbar = topbar
        tbl = QHBoxLayout(topbar)
        tbl.setContentsMargins(24, 0, 12, 0)
        tbl.setSpacing(20)  # padding between title / search / buttons

        # ── Left section (title) ─────────────────────────────────────────
        # Hugs its text and sits at the left edge.
        left_section = self._title_section = QWidget()
        left_section.setObjectName("transparentBg")
        ls = QHBoxLayout(left_section)
        ls.setContentsMargins(0, 0, 0, 0)
        ls.setSpacing(12)
        self._page_name = "Library"
        self.page_title = QLabel(self._page_name)
        self.page_title.setTextFormat(Qt.TextFormat.PlainText)
        self.page_title.setObjectName("pageTitle")
        self.page_title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        ls.addWidget(self.page_title, 1)
        # How many entries this page holds: dim, beside the title.
        self._page_count = QLabel("")
        self._style_page_count()
        ls.addWidget(self._page_count, 0, Qt.AlignmentFlag.AlignBaseline)
        left_section.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        tbl.addWidget(left_section, 0)

        # Stretch absorbs leftover space on the left side of the search box
        tbl.addStretch(1)

        # ── Search box (flexible width with sane bounds) ─────────────────
        self.search_box = QLineEdit()
        self.search_box.setObjectName("search")
        self.search_box.setProperty("mainSearch", True)
        self.search_box.setPlaceholderText("Search games…")
        self.search_box.setMinimumWidth(220)
        self.search_box.setMaximumWidth(560)
        self.search_box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(150)
        self._search_timer.timeout.connect(self._run_active_search)
        self.search_box.textChanged.connect(self._on_search)
        # Eye joins the search box on its left (added below), close by.
        self._search_row = QHBoxLayout()
        self._search_row.setSpacing(8)
        self._search_row.addWidget(self.search_box)
        # 6 : 1 (stretch before) : 2 (stretch after): the search row —
        # box plus the labelled + and gear — takes most of the room until
        # the box reaches its 560 max; past that the two stretches keep
        # the group where it always sat. At 3 the labels came out of the
        # box's share and squeezed it while the bar sat half empty.
        tbl.addLayout(self._search_row, 6)

        # ── Show hidden toggle (eye-slash icon, lights up when active) ───
        self._show_hidden_btn = QPushButton()
        self._show_hidden_btn.setIcon(ph_icon("eye-slash", 20))
        self._show_hidden_btn.setCheckable(True)
        self._show_hidden_btn.setChecked(False)
        self._show_hidden_btn.setFixedSize(36, 36)
        self._show_hidden_btn.setObjectName("iconBtn")
        self._show_hidden_btn.setToolTip(tips.show_hidden("games"))
        self._show_hidden_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self._show_hidden_btn.toggled.connect(self._on_toggle_show_hidden)
        self._apply_hidden_btn_style(self.config.get("accent_color", DEFAULT_ACCENT))
        # Eye filters what the search shows, so it sits left of it; + and
        # gear follow right after the box, the same 8 px away as the eye.
        # The free space goes to one stretch before the window controls.
        self._search_row.insertWidget(0, self._show_hidden_btn)
        self._act_row = QHBoxLayout()
        self._act_row.setSpacing(4)
        self._search_row.addLayout(self._act_row)

        # Stretch absorbs leftover space on the right side of the search box
        tbl.addStretch(2)

        # ── Right section (add/cover + window controls) ──────────────────
        right_section = QWidget()
        right_section.setObjectName("rightSection")
        rs = QHBoxLayout(right_section)
        rs.setContentsMargins(0, 0, 0, 0)
        rs.setSpacing(4)

        # Icon only, styled like the hidden-games toggle; the label is
        # the tooltip (and changes with the page: game / utility).
        self.add_btn = QPushButton()
        self._add_kind = "game"
        self.add_btn.setIcon(self._add_icon("game"))
        self.add_btn.setIconSize(QSize(20, 20))
        self.add_btn.setFixedSize(36, 36)
        self.add_btn.setObjectName("iconBtn")
        self.add_btn.setToolTip(tips.ADD_GAME)
        self.add_btn.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.add_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.add_btn.clicked.connect(self._add_game)
        # Settings: icon + text in Add Game's own style, so the two read as a
        # pair. Left of Add Game on purpose — Add Game then sits between it
        # and the window controls, so a slip can't hit minimise.
        self.btn_settings = QPushButton()
        self.btn_settings.setObjectName("iconBtn")
        self.btn_settings.setIcon(ph_icon("gear", 20))
        self.btn_settings.setIconSize(QSize(20, 20))
        self.btn_settings.setFixedSize(36, 36)
        self.btn_settings.setToolTip(tips.SETTINGS)
        self.btn_settings.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.btn_settings.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_settings.clicked.connect(lambda: self._show_settings())
        # + and gear right after the search box (Add first); the right
        # side keeps only the window controls.
        self._act_row.addWidget(self.add_btn)
        self._act_row.addWidget(self.btn_settings)

        # Window controls
        self._min_btn   = self._make_win_btn("─", lambda: self.showMinimized())
        self._max_btn   = self._make_win_btn("☐", self._toggle_max)
        self._close_btn = self._make_win_btn("✕", self.close, danger=True)
        rs.addWidget(self._min_btn)
        rs.addWidget(self._max_btn)
        rs.addWidget(self._close_btn)

        right_section.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        tbl.addWidget(right_section, 0)

        rv.addWidget(topbar)
        self._tb_labels = None
        self._tb_fit_filter = _RunDotPlacer(self._fit_topbar_labels, self)
        topbar.installEventFilter(self._tb_fit_filter)
        self._set_topbar_labels(True)

        # Stacked pages
        self.stack = QStackedWidget()
        self.library_page  = LibraryPage(self.config)
        self.tools_page    = LibraryPage(self.config, is_tool=1)
        self.library_page.running_changed.connect(self._sync_run_dots)
        self.tools_page.running_changed.connect(self._sync_run_dots)
        # Library and Tools are two separate LibraryPage instances, each with
        # its own _running_games. Force Terminate needs to see BOTH to detect
        # that another entry is live in the same Wine prefix (tools may share
        # a game's prefix), so give each page a handle on its sibling.
        self.library_page._sibling_page = self.tools_page
        self.tools_page._sibling_page   = self.library_page
        # Settings page: NOT built here — see the settings_page property. It
        # was half of this window's construction time, all before the first
        # frame, for a page that only shows when Settings is opened.
        self.logs_page     = LogsPage()
        self.library_page.status_message.connect(self._set_status)
        self.library_page.status_warning.connect(lambda m: self._set_status(m, warn=True))
        self.library_page.launch_notes_changed.connect(self._refresh_game_log_head)
        self.library_page.game_launched.connect(self._on_game_launched)
        self.tools_page.status_message.connect(self._set_status)
        self.tools_page.status_warning.connect(lambda m: self._set_status(m, warn=True))
        self.tools_page.launch_notes_changed.connect(self._refresh_game_log_head)
        self.tools_page.game_launched.connect(self._on_game_launched)
        for _pg in (self.library_page, self.tools_page):
            _pg.game_exited.connect(self._on_game_exited)
            _pg.prefixes_changed.connect(lambda: self._prefix_stats.refresh_list())
        # Library<->Tools conversion: the edited page rebuilds itself; the
        # sibling page must rebuild too so the entry appears on / vanishes from
        # the other grid. Cross-wire each page's converted signal to the other.
        self.library_page.converted.connect(self.tools_page.reload)
        self.tools_page.converted.connect(self.library_page.reload)
        # Wire prefix run bridge → live append in Run in Prefix log tab
        _prefix_run_bridge.line_ready.connect(self.logs_page.append_prefix_line)
        # Wire winetricks bridge → live append in Winetricks log tab
        _winetricks_bridge.line_ready.connect(self.logs_page.append_winetricks_line)
        self.stack.addWidget(self.library_page)
        self.stack.addWidget(self.tools_page)
        self.history_page = HistoryPage()
        self.history_page.restore_requested.connect(self._restore_from_history)
        self.stack.addWidget(self.history_page)
        # Top-bar count beside the page title: each page reports its own;
        # switching pages shows the new page's last count at once.
        for _pg in (self.library_page, self.tools_page, self.history_page):
            _pg.view_count.connect(lambda n, p=_pg: self._on_view_count(p, n))
        self.stack.currentChanged.connect(lambda _i: self._search_timer.stop())
        self.stack.currentChanged.connect(lambda _i: self._sync_page_count())
        for _pg in (self.library_page, self.tools_page):
            _pg.history_changed.connect(self._history_changed)
        # Settings opens as a dialog (SettingsDialog) and Logs lives in the
        # status-bar drawer — neither is a stack page any more. The settings
        # page is still ONE object for the app's life (its install workers
        # must outlive any one dialog) — created right after the first frame
        # (_after_first_frame), or on first use if that comes sooner.
        # Keep the screen awake while a controller is in use during a game
        # (desktops only count keyboard/mouse as activity).
        self._keepawake = _ControllerKeepAwake(self._keepawake_running_games,
                                               lambda: self.config, self)
        _stack_wrapper = QWidget()
        _sw = QHBoxLayout(_stack_wrapper)
        # 4px right margin keeps the scrollbar clear of the window border and
        # the 6px resize zone — without it the resize cursor fires before the
        # scrollbar is reachable. Status bar and topbar are outside this wrapper
        # so they still extend edge to edge.
        _sw.setContentsMargins(0, 0, 4, 0)
        _sw.setSpacing(0)
        _sw.addWidget(self.stack)

        # ── Logs drawer: slides up from the status bar ───────────────────
        self.logs_page.compact()
        self._logs_drawer = QFrame()
        self._logs_drawer.setObjectName("logsDrawer")
        self._logs_drawer.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        _ld = QVBoxLayout(self._logs_drawer)
        _ld.setContentsMargins(0, 0, 4, 0)
        _ld.setSpacing(0)
        _ld.addWidget(self.logs_page)
        self._logs_split = QSplitter(Qt.Orientation.Vertical)
        self._logs_split.setObjectName("logsSplit")
        self._logs_split.setChildrenCollapsible(False)
        self._logs_split.setHandleWidth(7)
        self._logs_split.addWidget(_stack_wrapper)
        self._logs_split.addWidget(self._logs_drawer)
        self._logs_split.setStretchFactor(0, 1)
        self._logs_split.setStretchFactor(1, 0)
        self._logs_drawer.setMinimumHeight(160)
        self._logs_drawer.hide()
        rv.addWidget(self._logs_split, 1)

        # Status bar
        self.status_lbl = QLabel("  Ready")
        self.status_lbl.setObjectName("statusBar")
        self._status_timer = QTimer(self)
        self._status_timer.setSingleShot(True)
        self._status_timer.timeout.connect(lambda: self._show_idle_status())
        # Prefix count / size in the idle line — see PrefixStats for when it
        # actually touches the disk (startup once, then only what changed).
        self._prefix_stats = PrefixStats(self)
        self._prefix_stats.updated.connect(self._on_prefix_stats)
        # The count is a cheap folder listing, so it shows as soon as the
        # window is up ("… · calculating…"); the size walk waits a few seconds
        # so it doesn't compete with NAGO's own startup I/O.
        QTimer.singleShot(0, lambda: self._prefix_stats.refresh_list(measure=False))
        QTimer.singleShot(3000, self._prefix_stats.refresh_list)
        self.status_lbl.setFixedHeight(32)
        # Logs toggle rides inside the status bar's own label (a layout on the
        # QLabel), so the bar keeps its frame styling — border, corner radius —
        # with nothing new to theme.
        self._logs_btn = QPushButton("Logs  \u25b4", self.status_lbl)
        self._logs_btn.setObjectName("logsToggle")
        self._logs_btn.setCheckable(True)
        self._logs_btn.setFixedHeight(22)
        self._logs_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self._logs_btn.setToolTip(tips.LOGS_SHOW)
        self._logs_btn.toggled.connect(self._set_logs_open)
        # Positioned by hand (not a layout on the label): a layout would sit
        # inside the label's padding, and widening the padding to keep long
        # status text clear of the button would push the button too.
        self.status_lbl.setStyleSheet("QLabel#statusBar { padding-right: 100px; }")
        self.status_lbl.installEventFilter(self)
        rv.addWidget(self.status_lbl)
        self._restyle_logs_drawer()

        main_h.addWidget(right)


    def _style_page_count(self):
        self._page_count.setStyleSheet(
            f"color: {_t('#6e6e77', '#a1a1aa')}; background: transparent;"
            " font-size: 16px; font-weight: 500;")

    def _on_view_count(self, page, n: int):
        """A page reported its count; shown only while that page is current."""
        if self.stack.currentWidget() is page:
            count = str(n) if n is not None and n >= 0 else ""
            if count != self._page_count.text():
                self._page_count.setText(count)
                self._fit_topbar_labels()

    def _sync_page_count(self):
        page = self.stack.currentWidget()
        self._on_view_count(page, getattr(page, "last_count", -1))

    def _set_actions_apply(self, on: bool):
        """Add and the hidden-games toggle only mean something on card
        grids. In the icon group they grey out elsewhere (History) so the
        group keeps its shape; the labelled layout hides them as before."""
        for b in (self.add_btn, self._show_hidden_btn):
            b.setVisible(True)
            b.setEnabled(on)

    @staticmethod
    def _add_icon(kind: str) -> QIcon:
        """Add button icon: a gamepad (or, on Utilities, a toolbox) with a +,
        from assets/icons/add-game.svg / add-utility.svg, in the theme's icon
        colour, with a dimmed copy for when it's greyed out. Falls back to
        Phosphor's plus-circle if the file isn't there, so never blank."""
        col = _ICON_DEFAULT_DARK if _current_theme() == "dark" else _ICON_DEFAULT_LIGHT
        name = "add-utility" if kind == "tool" else "add-game"
        normal = store_icon(name, 20, col)
        if normal.isNull():
            return ph_icon("plus-circle", 20)
        dim_c = QColor(col)
        dim_c.setAlpha(70)                  # same strength as ph_icon's disabled copy
        dim = store_icon(name, 20, dim_c.name(QColor.NameFormat.HexArgb))
        icon = QIcon()
        for mode, src in ((QIcon.Mode.Normal, normal), (QIcon.Mode.Disabled, dim)):
            for sz in src.availableSizes() or [QSize(20, 20)]:
                icon.addPixmap(src.pixmap(sz), mode)
        return icon

    def _refresh_add_icon(self):
        self.add_btn.setIcon(self._add_icon(getattr(self, "_add_kind", "game")))
        if getattr(self, "_tb_labels", None) is not None:
            self._set_topbar_labels(self._tb_labels, force=True)   # theme colours

    # ── Add / Settings: icon + text when there's room, icons when not ──────────
    _TB_SAMPLE = "The Witcher 3: Wild Hunt"     # the search box must fit a name like this

    def _tb_label_text(self, btn) -> str:
        if btn is self.btn_settings:
            return "Settings"
        return "Add utility" if getattr(self, "_add_kind", "game") == "tool" else "Add game"

    def _set_topbar_labels(self, on: bool, force: bool = False):
        if on == self._tb_labels and not force:
            return
        self._tb_labels = on
        css = ("QPushButton#iconBtn { padding: 0 12px; font-size: 14px; font-weight: 600; }"
               f"QPushButton#iconBtn:disabled {{ color: {_t('#3d3d44', '#c6c6ce')}; }}")
        for b in (self.add_btn, self.btn_settings):
            if on:
                b.setText(f"  {self._tb_label_text(b)}")
                b.setStyleSheet(css)
                b.ensurePolished()
                b.setMinimumSize(0, 36)
                b.setMaximumSize(16777215, 36)
                b.setFixedWidth(b.sizeHint().width())   # its own width, never stretched
            else:
                b.setText("")
                b.setStyleSheet("")
                b.setFixedSize(36, 36)
        self.btn_settings.setToolTip(tips.SETTINGS_SHORT if on else tips.SETTINGS)

    def _set_page_title(self, name: str):
        self._page_name = name
        self._fit_topbar_labels()

    def _fit_topbar_labels(self):
        """Labels whenever the bar has the room: with labels in (the longer
        Add label, "Add utility", so changing pages never flips it) and the
        search box held to a long game name's width, the bar's minimum must
        still fit. Measured on the real layout with updates held off, so
        nothing paints. Going back to labels needs 12 px more than dropping
        them, so a window edge resting on the line can't flicker.

        It used to compare the box's proportional share instead, and the box
        gives up width 3:2 with the empty stretch beside it — so it "ran out
        of room" with hundreds of empty pixels still on the bar."""
        cur = getattr(self, "_tb_labels", None)
        if cur is None:
            return
        tb = self._topbar
        need = self.search_box.fontMetrics().horizontalAdvance(self._TB_SAMPLE) + 60
        tb.setUpdatesEnabled(False)
        try:
            title = self.page_title
            fm = title.fontMetrics()
            width = fm.horizontalAdvance(self._page_name) + 2
            section = self._title_section
            count_width = self._page_count.sizeHint().width() + section.layout().spacing()
            section.setFixedWidth(width + count_width)
            self._set_topbar_labels(True)
            self.add_btn.setText("  Add utility")
            self.add_btn.setFixedWidth(self.add_btn.sizeHint().width())
            self.search_box.setMinimumWidth(max(220, need))
            self._act_row.invalidate()
            self._search_row.invalidate()
            tb.layout().invalidate()
            fits = tb.layout().minimumSize().width() + (0 if cur else 12) <= tb.width()
            self._set_topbar_labels(fits, force=True)
            # While labelled the box keeps a long name's width; the empty
            # stretch gives way first.
            self.search_box.setMinimumWidth(max(220, need) if fits else 220)
            # Give up the title before search, actions or window controls
            # overlap. On very small screens let the search box shrink too.
            self._act_row.invalidate()
            self._search_row.invalidate()
            tb.layout().invalidate()
            deficit = max(0, tb.layout().minimumSize().width() - tb.width())
            available = max(0, width - deficit)
            if deficit > width:
                self.search_box.setMinimumWidth(max(0, 220 - (deficit - width)))
            section.setFixedWidth(available + count_width)
            shown = fm.elidedText(self._page_name, Qt.TextElideMode.ElideRight, available)
            title.setText(shown)
            title.setToolTip(self._page_name if shown != self._page_name else "")
            tb.layout().activate()
        finally:
            tb.setUpdatesEnabled(True)

    def _set_add_label(self, text: str):
        """Add button's label for the page: its tooltip when it's an icon."""
        self.add_btn.setToolTip(text)
        kind = "tool" if self.stack.currentWidget() is self.tools_page else "game"
        if kind != getattr(self, "_add_kind", "game"):
            self._add_kind = kind
            self._refresh_add_icon()        # also re-labels it (Add game / Add utility)

    def _set_nav_checked(self, active):
        """Check one nav page button (or none, for a category) and clear the
        rest. Auto-exclusive buttons ignore setChecked(False) on the checked
        one, hence the off/set/on; it also works across the top list and the
        icon row, which Qt's own grouping can't."""
        for b in (self.btn_library, self.btn_tools, self.btn_history):
            b.setAutoExclusive(False)
            b.setChecked(b is active)
            b.setAutoExclusive(True)

    _NAV_ICONS = (("btn_library", "stack"), ("btn_tools", "toolbox"), ("btn_history", "clock"))
    # Pages and categories you're not on: the theme's 4th text grey on dark,
    # 6th on light — dimmer than the page you're on, still easy to read.
    # (Was #55555e / #b4b4bc, which faded them out.)
    _NAV_DIM = ("#7e7e88", "#a1a1aa")

    def _style_secondary_nav(self):
        """Every page and category you're not on is dimmed (icons too); the
        one you're on takes the accent colour as before, its icon the normal
        grey. Hover brightens any of them."""
        app = QApplication.instance()
        acc2 = (app.property("nagoAccent2") if app else None) or DEFAULT_ACCENT2
        dim = _t(*self._NAV_DIM)
        hov = _t("#d4d4d8", "#3f3f46")

        def _css(obj, extra=""):
            return (f"QPushButton#{obj} {{ color: {dim}; {extra} }}"
                    f"QPushButton#{obj}:hover {{ color: {hov}; }}"
                    f"QPushButton#{obj}:checked {{ color: {acc2}; }}")
        for attr, _icon in self._NAV_ICONS:
            getattr(self, attr).setStyleSheet(_css("sideBtn"))
        # A category row showing the running dot makes room for it on the
        # right (its name ellipsises a little sooner); the others don't.
        self._cat_css = (_css("catBtn"), _css("catBtn", "padding-right: 30px;"))
        for b in getattr(self, "_cat_buttons", {}).values():
            d = getattr(b, "_run_dot", None)
            b.setStyleSheet(self._cat_css[bool(d is not None and not d.isHidden())])
        self._sync_nav_dim_icons()
        for b in self._run_dot_buttons():
            d = getattr(b, "_run_dot", None)
            if d is not None:
                d.update()

    def _sync_nav_dim_icons(self, *_):
        dim = _t(*self._NAV_DIM)
        for attr, icon in self._NAV_ICONS:
            b = getattr(self, attr)
            b.setIcon(ph_icon(icon, 20, None if b.isChecked() else dim))

    # ── Running dots ──────────────────────────────────────────────────────────

    def _run_dot_buttons(self) -> list:
        if not hasattr(self, "btn_tools"):
            return []
        return [self.btn_library, self.btn_tools] + list(getattr(self, "_cat_buttons", {}).values())

    def _sync_run_dots(self, *_):
        """Dot on Library / Utilities / each category holding something that
        is running right now. Driven by the pages' running_changed."""
        btns = self._run_dot_buttons()
        if not btns or not hasattr(self, "tools_page"):
            return
        lp = self.library_page
        lib_ids = lp.running_ids()
        cats = set()
        for gid in lib_ids:
            cats |= lp._game_cats.get(gid, set())
        on = {self.btn_library: bool(lib_ids), self.btn_tools: bool(self.tools_page.running_ids())}
        for cid, b in self._cat_buttons.items():
            on[b] = cid in cats
        for b, show in on.items():
            d = getattr(b, "_run_dot", None)
            if d is None:
                if not show:
                    continue
                if getattr(self, "_run_dot_filter", None) is None:
                    self._run_dot_filter = _RunDotPlacer(self._place_run_dots, self)
                d = b._run_dot = _RunDot(b)
                b.installEventFilter(self._run_dot_filter)
            d.setVisible(show)
        css = getattr(self, "_cat_css", None)
        if css:
            for b in self._cat_buttons.values():
                want = css[bool(on.get(b))]
                if b.styleSheet() != want:
                    b.setStyleSheet(want)
        self._place_run_dots()

    def _place_run_dots(self):
        """One column for every dot: 14 px (the rows' text padding) in from
        the narrowest row's right edge, so the category rows losing width to
        their scrollbar don't knock the dots out of line."""
        btns = [b for b in self._run_dot_buttons() if getattr(b, "_run_dot", None) is not None]
        if not btns:
            return
        vp = self._cat_scroll.viewport()
        right = min([b.mapTo(self, QPoint(b.width(), 0)).x() for b in self._run_dot_buttons()]
                    + [vp.mapTo(self, QPoint(vp.width(), 0)).x()])
        for b in btns:
            d = b._run_dot
            x = right - 14 - d.width() - b.mapTo(self, QPoint(0, 0)).x()
            d.move(x, (b.height() - d.height()) // 2)

    def _sidebar_btn(self, text: str) -> QPushButton:
        btn = QPushButton(f"  {text}")
        btn.setObjectName("sideBtn")
        btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        # Match category button height (40) so the sidebar reads as a single
        # consistent column.  Visual hierarchy between primary nav and
        # categories comes from QSS (font weight / object name), not height.
        btn.setFixedHeight(40)
        return btn

    # ── Category sidebar helpers ──────────────────────────────────────────────

    def _rebuild_cat_buttons(self):
        # Suspend updates on BOTH the container and the enclosing scroll area.
        # Disabling updates on the container alone isn't enough: when we clear
        # the layout, the container's height briefly collapses to ~0, and the
        # scroll area — still painting — sees "content fits" and hides the
        # vertical scrollbar.  That widens the viewport by ~12px, expanding the
        # buttons (Expanding sizePolicy).  As soon as the new buttons are added
        # the scrollbar comes back and the buttons snap narrower.  Result: a
        # visible width-flicker on every add/rename/delete when the list is
        # long enough to scroll.  Suspending updates on the scroll area too
        # keeps the scrollbar (and therefore the viewport width) stable until
        # the rebuild is fully committed.
        self._cat_container.setUpdatesEnabled(False)
        self._cat_scroll.setUpdatesEnabled(False)
        try:
            # Fully clear the layout (widgets, spacers, stretches)
            while self._cat_vbox.count():
                item = self._cat_vbox.takeAt(0)
                w = item.widget()
                if w is not None:
                    w.deleteLater()
            self._cat_buttons.clear()

            cats = db_get_categories()
            for cat in cats:
                btn = self._make_cat_btn(cat)
                self._cat_vbox.addWidget(btn)
                self._cat_buttons[cat["id"]] = btn

            self._cat_vbox.addStretch()

            # Restore active selection if still valid
            if self._active_cat_id and self._active_cat_id in self._cat_buttons:
                self._cat_buttons[self._active_cat_id].setChecked(True)
            self._style_secondary_nav()      # dimmed rows + room for the dot
            self._sync_run_dots()
        finally:
            self._cat_scroll.setUpdatesEnabled(True)
            self._cat_container.setUpdatesEnabled(True)

    def _make_cat_btn(self, cat: dict) -> QPushButton:
        btn = DraggableCategoryButton(cat['name'], cat["id"])
        btn.setObjectName("catBtn")
        btn.setCheckable(True)
        # Auto-exclusive within _cat_container so clicking the already-active
        # category doesn't un-check it (which would cause a visible flicker
        # before _show_category re-checks it).  Cross-group de-selection
        # (Library/Settings ↔ categories) is still handled explicitly in the
        # show methods, since those buttons live in a different parent widget.
        btn.setAutoExclusive(True)
        btn.setFixedHeight(40)
        btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        # A long name used to widen the whole list past the sidebar (cut off
        # by the scroll area's edge); now it stays inside its row and stops
        # short of where the running dot sits.
        btn.setMinimumWidth(1)
        cid = cat["id"]
        btn.clicked.connect(lambda checked, c=cid, n=cat["name"]: self._show_category(c, n))
        btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        btn.customContextMenuRequested.connect(
            lambda pos, c=cid, b=btn: self._cat_context_menu(pos, c, b))
        # Delete / F2 keyboard shortcuts — routed through the same handlers as
        # the right-click menu so confirmation dialogs and rename UI stay
        # identical between mouse and keyboard paths.
        btn.delete_requested.connect(self._delete_category)
        btn.rename_requested.connect(lambda c=cid, b=btn: self._rename_category(c, b))
        return btn

    def _reorder_categories(self, src_id: int, target_id: int):
        """Move src_id to just before target_id in the sidebar sort order.
        target_id == -1 means append at end.
        Re-numbers sort_pos as clean contiguous integers."""
        if src_id == target_id:
            return
        ids = list(self._cat_buttons.keys())
        if src_id not in ids:
            return
        if target_id != -1 and target_id not in ids:
            return

        new_order = [cid for cid in ids if cid != src_id]
        if target_id == -1:
            new_order.append(src_id)
        else:
            tgt_idx = new_order.index(target_id)
            new_order.insert(tgt_idx, src_id)

        con = db_con()
        try:
            for pos, cid in enumerate(new_order):
                con.execute("UPDATE categories SET sort_pos=? WHERE id=?", (pos, cid))
            con.commit()
        finally:
            con.close()
        self._rebuild_cat_buttons()

    def _show_category(self, cat_id: int, cat_name: str):
        # Deselect nav buttons. Plain setChecked(False) is a no-op on the
        # active button of an auto-exclusive group, so use the off/uncheck/on
        # dance (same pattern used for the category buttons). Clears all three,
        # including btn_tools when arriving from the Tools page.
        self._set_nav_checked(None)
        # Deselect other cat buttons
        for cid, b in self._cat_buttons.items():
            b.setChecked(cid == cat_id)
        self._active_cat_id = cat_id
        self.stack.setCurrentWidget(self.library_page)
        self._set_page_title(cat_name)
        self.search_box.setVisible(True)
        self._set_actions_apply(True)
        self._set_add_label(f"Add game to {cat_name}")
        # _enter_grid resyncs the shared search box text and hidden toggle to
        # the Library's own state — otherwise a filter typed on the Tools page
        # would linger in the box while the Library filters by its own text.
        self._enter_grid(self.library_page, cat_id)
        # Persist for next launch — written immediately so a crash/kill before
        # closeEvent still saves the last category. These keys were previously
        # piggybacking on the old wholesale save_config(self.config) in
        # closeEvent; that save was removed in the config-clobber fix (12-07),
        # exposing that they were never explicitly persisted. 12-07.
        self.config["last_view"] = "category"
        self.config["last_category_id"] = cat_id
        merge_save_config({"last_view": "category", "last_category_id": cat_id})

    def _cat_context_menu(self, pos, cat_id: int, btn: QPushButton):
        menu = QMenu(self)
        menu.setWindowFlags(menu.windowFlags()
                            | Qt.WindowType.FramelessWindowHint
                            | Qt.WindowType.NoDropShadowWindowHint)
        menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        menu.setStyleSheet(_menu_stylesheet())

        rename_act, _ = _make_menu_row(menu, "pencil-simple", "Rename")
        menu.addAction(rename_act)
        menu.addSeparator()
        delete_act, _ = _make_menu_row(menu, "trash", "Delete Category")
        menu.addAction(delete_act)

        action = menu.exec(btn.mapToGlobal(pos))
        if action == rename_act:
            self._rename_category(cat_id, btn)
        elif action == delete_act:
            self._delete_category(cat_id)

    def _add_category(self):
        name, ok = self._input_dialog("New Category", "Category name:")
        if ok and name.strip():
            name = name.strip()
            try:
                db_add_category(name)
                self._rebuild_cat_buttons()
                self._set_status(f"Category '{name}' added")
            except Exception:
                NAGOMessageBox.warning(self, "Duplicate", f"A category named '{name}' already exists.")

    def _rename_category(self, cat_id: int, btn: QPushButton):
        current = (getattr(btn, "full_name", None) or btn.text()).strip()
        name, ok = self._input_dialog("Rename Category", "New name:", current)
        if ok and name.strip():
            name = name.strip()
            try:
                db_rename_category(cat_id, name)
                self._rebuild_cat_buttons()
                # Update page title if this category is active
                if self._active_cat_id == cat_id:
                    self._set_page_title(name)
                    self._set_add_label(f"Add game to {name}")
                self._set_status(f"Renamed to '{name}'")
            except Exception:
                NAGOMessageBox.warning(self, "Duplicate", f"A category named '{name}' already exists.")

    def _delete_category(self, cat_id: int):
        reply = NAGOMessageBox.question(
            self, "Delete Category",
            "Delete this category?\nGames in it won't be deleted."
        )
        if reply == QMessageBox.StandardButton.Yes:
            db_delete_category(cat_id)
            if self._active_cat_id == cat_id:
                self._active_cat_id = None
                self._show_library()
            self._rebuild_cat_buttons()
            self._set_status("Category deleted")

    def _input_dialog(self, title: str, label: str, default: str = "") -> tuple[str, bool]:
        """Simple inline input dialog styled to match the app."""
        dlg = _NAGODialog(self)
        dlg.setWindowTitle(title)
        dlg.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        dlg.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        dlg.setMinimumWidth(340 + dlg._SHADOW * 2)
        _outer = QVBoxLayout(dlg)
        _outer.setContentsMargins(dlg._SHADOW, dlg._SHADOW, dlg._SHADOW, dlg._SHADOW)
        _outer.setSpacing(0)
        _root = QFrame()
        _root.setObjectName("dialogRoot")
        _outer.addWidget(_root)
        lv = QVBoxLayout(_root)
        lv.setContentsMargins(24, 24, 24, 24)
        lv.setSpacing(12)
        t = QLabel(title); t.setObjectName("dlgTitle"); lv.addWidget(t)
        lbl = QLabel(label); lbl.setObjectName("fieldHintSm"); lv.addWidget(lbl)
        inp = QLineEdit(default); inp.setObjectName("dlgInput"); lv.addWidget(inp)
        inp.selectAll()
        row = QHBoxLayout()
        cancel = QPushButton("  Cancel"); cancel.setObjectName("secondary")
        cancel.setIcon(ph_icon("x", 22))
        cancel.clicked.connect(dlg.reject)
        ok = QPushButton("OK"); ok.setObjectName("primary")
        ok.clicked.connect(dlg.accept)
        inp.returnPressed.connect(dlg.accept)
        row.addWidget(cancel); row.addStretch(); row.addWidget(ok)
        lv.addLayout(row)
        result = dlg.exec()
        return inp.text(), result == QDialog.DialogCode.Accepted

    def _show_library(self):
        self._active_cat_id = None
        # Auto-exclusive blocks programmatic setChecked(False) — toggle off, uncheck, restore.
        for b in self._cat_buttons.values():
            b.setAutoExclusive(False)
            b.setChecked(False)
            b.setAutoExclusive(True)
        self.stack.setCurrentWidget(self.library_page)
        self._set_nav_checked(self.btn_library)
        self._set_page_title("Library")
        self.search_box.setVisible(True)
        self._set_actions_apply(True)
        self._set_add_label("Add game")
        self._enter_grid(self.library_page, None)
        self.config["last_view"] = "library"
        self.config["last_category_id"] = None
        merge_save_config({"last_view": "library", "last_category_id": None})

    def _show_tools(self):
        """Tools grid — top-level peer of Library, fed by is_tool=1. Flat grid:
        never wired to categories, so cat is always None."""
        self._active_cat_id = None
        # Auto-exclusive blocks programmatic setChecked(False) — toggle off, uncheck, restore.
        for b in self._cat_buttons.values():
            b.setAutoExclusive(False)
            b.setChecked(False)
            b.setAutoExclusive(True)
        self.stack.setCurrentWidget(self.tools_page)
        self._set_nav_checked(self.btn_tools)
        self._set_page_title(UTIL_NOUN_PLURAL)
        self.search_box.setVisible(True)
        self._set_actions_apply(True)
        self._set_add_label(f"Add {UTIL_NOUN.lower()}")
        self._enter_grid(self.tools_page, None)
        self.config["last_view"] = "tools"
        self.config["last_category_id"] = None
        merge_save_config({"last_view": "tools", "last_category_id": None})

    def _show_history(self):
        """History list — not a card grid: the search box filters it, Add and
        the hidden toggle don't apply."""
        self._active_cat_id = None
        for b in self._cat_buttons.values():
            b.setAutoExclusive(False)
            b.setChecked(False)
            b.setAutoExclusive(True)
        self.stack.setCurrentWidget(self.history_page)
        self._set_nav_checked(self.btn_history)
        self._set_page_title("History")
        self.search_box.setVisible(True)
        self.search_box.blockSignals(True)
        self.search_box.setText(self.history_page.filter_text())
        self.search_box.blockSignals(False)
        self.search_box.setPlaceholderText("Search history…")
        self._set_actions_apply(False)
        self.history_page.refresh()
        self.config["last_view"] = "history"
        self.config["last_category_id"] = None
        merge_save_config({"last_view": "history", "last_category_id": None})

    def _history_changed(self):
        try:
            self.history_page.refresh()
        except (AttributeError, RuntimeError):
            pass

    def _restore_from_history(self, hid: int):
        """Put a History game back in the Library with what History knew:
        name, paths, store id, playtime, launch args, env vars. Nothing is
        asked unless the same game is already in the Library."""
        import html
        try:
            con = db_con()
            cur = con.execute("SELECT * FROM history WHERE id=?", (hid,))
            r = cur.fetchone()
            cols = [d[0] for d in cur.description]
            con.close()
        except Exception as e:
            _NAGOLog.session(f"[history] restore {hid}: {e}")
            return
        if not r:
            return
        h = dict(zip(cols, r))
        name = h.get("name") or ""
        lp = self.library_page
        dup = history_find_library_match(h)
        if dup:
            box = NAGOMessageBox(
                "question", "Already in Library",
                f"<b>{html.escape(dup.get('name') or name)}</b> is already in your library. "
                f"Replace its launch arguments and environment variables with the ones "
                f"saved in History?<br><br>Either way it keeps the higher playtime.",
                parent=self, buttons=("Cancel", "Keep current", "Replace"),
                default_button="Replace")
            box.exec()
            choice = box.result_label()
            if choice not in ("Keep current", "Replace"):
                return
            sets = {}
            hp = int(h.get("playtime_minutes") or 0)
            if hp > int(dup.get("playtime_minutes") or 0):
                sets["playtime_minutes"] = hp
                sets["last_session_minutes"] = int(h.get("last_session_minutes") or 0)
            if (h.get("last_played") or "") > (dup.get("last_played") or ""):
                sets["last_played"] = h.get("last_played") or ""
            if choice == "Replace":
                sets["launch_args"] = h.get("launch_args") or ""
                sets["env_vars"] = h.get("env_vars") or ""
            try:
                con = db_con()
                if sets:
                    con.execute("UPDATE games SET " + ", ".join(f"{k}=?" for k in sets)
                                + " WHERE id=?", tuple(sets.values()) + (dup["id"],))
                history_icon_to_game(con, h, dup["id"], dup.get("name") or name)
                _ic = con.execute("SELECT icon_path FROM games WHERE id=?", (dup["id"],)).fetchone()
                sets["icon_path"] = (_ic[0] if _ic else "") or ""
                if float(h.get("rating") or 0) and not float(dup.get("rating") or 0):
                    con.execute("UPDATE games SET rating=? WHERE id=?",
                                (float(h["rating"]), dup["id"]))
                    sets["rating"] = float(h["rating"])
                _dcats = history_cats_to_game(con, h, dup["id"])
                history_saves_to_game(con, h, dup["id"])
                _sv = ("backup_key", "ludusavi_title", "ludusavi_confirmed",
                       "use_ludusavi", "custom_save_paths")
                _svr = con.execute(f"SELECT {', '.join(_sv)} FROM games WHERE id=?",
                                   (dup["id"],)).fetchone()
                if _svr:
                    sets.update(zip(_sv, _svr))
                con.execute("DELETE FROM history WHERE id=?", (hid,))
                con.commit()
                con.close()
            except Exception as e:
                _NAGOLog.session(f"[history] merge into {dup['id']}: {e}")
                return
            for g in lp._all_games:
                if g["id"] == dup["id"]:
                    g.update(sets)
            lp._game_cats[dup["id"]] = set(_dcats)
            card = lp._cards.get(dup["id"])
            if card is not None and "playtime_minutes" in sets:
                card.update_playtime(sets["playtime_minutes"])
            self._history_changed()
            self._set_status(f"{name}: History merged into the Library entry")
            return
        gt = h.get("game_type") or "native"
        try:
            con = db_con()
            con.execute("""
                INSERT INTO games (name, exe_path, game_type, proton_path,
                                   umu_enabled, umu_gameid, umu_store,
                                   launch_args, env_vars, gog_id, install_dir,
                                   store_url, is_tool, playtime_minutes,
                                   last_session_minutes, last_played,
                                   sort_pos, added_at)
                VALUES (?, ?, ?, '', ?, '', ?, ?, ?, ?, ?, ?, 0, ?, ?, ?,
                        (SELECT COALESCE(MAX(sort_pos), 0) + 1 FROM games),
                        datetime('now'))
            """, (name, h.get("exe_path") or "", gt,
                  1 if gt in ("proton", "gog") else 0, h.get("umu_store") or "none",
                  h.get("launch_args") or "", h.get("env_vars") or "",
                  h.get("gog_id") or "", h.get("install_dir") or "",
                  h.get("store_url") or "", int(h.get("playtime_minutes") or 0),
                  int(h.get("last_session_minutes") or 0), h.get("last_played") or ""))
            new_id = con.execute("SELECT last_insert_rowid()").fetchone()[0]
            if gt in ("proton", "gog"):
                # Installed inside a prefix (kept when it moved to History):
                # run it from that prefix again, not a new empty one.
                _pfx = str(derive_prefix_path(name, new_id))
                _home_pfx = h.get("prefix_path") or _containing_prefix(h.get("exe_path") or "")
                if _home_pfx:
                    _ids, _paths = _live_prefix_claims(new_id)
                    if not _prefix_is_claimed(_home_pfx, _ids, _paths):
                        _pfx = _home_pfx
                owned = int(h.get("prefix_owned") or 0) if _pfx == h.get("prefix_path") else 1
                con.execute("UPDATE games SET prefix_path=?, prefix_owned=? WHERE id=?",
                            (_pfx, owned, new_id))
            history_icon_to_game(con, h, new_id, name)
            if float(h.get("rating") or 0):
                con.execute("UPDATE games SET rating=? WHERE id=?", (float(h["rating"]), new_id))
            _ncats = history_cats_to_game(con, h, new_id)
            history_saves_to_game(con, h, new_id)
            con.execute("DELETE FROM history WHERE id=?", (hid,))
            con.commit()
            cur = con.execute("SELECT * FROM games WHERE id=?", (new_id,))
            g = dict(zip([d[0] for d in cur.description], cur.fetchone()))
            con.close()
        except Exception as e:
            _NAGOLog.session(f"[history] restore insert for {name}: {e}")
            NAGOMessageBox.critical(self, "Restore", f"Couldn't restore {name}.\n\n{e}")
            return
        lp._all_games.append(g)
        lp._game_cats[new_id] = set(_ncats)
        card = lp._make_card(g)
        card.setVisible(False)
        lp._cards[new_id] = card
        lp._apply_filter(lp._current_filter_text, lp._current_category_id)
        _NAGOLog.session(f"[history] restored {name} → game {new_id}")
        self._history_changed()
        self._set_status(f"Restored {name} to your library")

    @property
    def settings_page(self) -> "SettingsPage":
        """The one SettingsPage, built on first access. _after_first_frame
        touches it as soon as the window is on screen, so its start-up checks
        (tool versions etc.) still run at launch — just after the window shows
        instead of delaying it."""
        sp = getattr(self, "_settings_page_obj", None)
        if sp is None:
            _t = time.perf_counter()
            sp = SettingsPage(self.config)
            sp.config_saved.connect(self._on_config_saved)
            sp.setParent(self)
            sp.hide()
            self._settings_page_obj = sp
            self._settings_build_ms = int((time.perf_counter() - _t) * 1000)
        return sp

    def _after_first_frame(self):
        """Runs once, right after the compositor first shows the window:
        the cards first (the page on screen before the other), then — a
        moment later, so the cards get painted first — the Settings page."""
        _NAGOLog.session(
            f"[startup] window on screen {_since_launch_ms()} ms after launch "
            f"({getattr(self, '_startup_marks', '')})")
        _t = time.perf_counter()
        _pages = [self.library_page, self.tools_page]
        if self.stack.currentWidget() is self.tools_page:
            _pages.reverse()
        for _pg in _pages:
            _pg._initial_reload()
        _cards_ms = int((time.perf_counter() - _t) * 1000)
        _keep = set(getattr(self.library_page, "_thumb_keys", set())) \
            | set(getattr(self.tools_page, "_thumb_keys", set()))
        threading.Thread(target=_prune_thumb_cache, args=(_keep,),
                         daemon=True).start()

        def _settings():
            self.settings_page   # build it now (see the property)
            _NAGOLog.session(
                f"[startup] cards {_cards_ms} ms · settings page "
                f"{getattr(self, '_settings_build_ms', 0)} ms (both after the "
                f"window) · ready {_since_launch_ms()} ms after launch")
        QTimer.singleShot(50, _settings)

    def _show_settings(self, tab: str = "gen"):
        """Open Settings as a dialog over the current view. One page object
        serves every open (its install workers outlive the dialog); the
        dialog borrows it and hands it back on close."""
        if getattr(self, "_settings_open", False):
            return
        self._settings_open = True
        page = self.settings_page
        try:
            page.revert()
            page.v2_restyle()
            page._v2_go(tab)
            dlg = SettingsDialog(page, self)
            dlg.exec()
        finally:
            page.setParent(self)
            page.hide()
            self._settings_open = False
            # Same stuck-:hover fix Add Game gets after its modal closes.
            self._resync_hover(self.btn_settings)

    def _restyle_logs_drawer(self):
        acc = self.config.get("accent_color", DEFAULT_ACCENT)
        self._logs_split.setStyleSheet(
            f"QSplitter#logsSplit::handle {{ background: {_t('#26272b', '#e4e4e9')};"
            f" border-top: 1px solid {_t('#333438', '#d4d4da')}; }}"
            f"QFrame#logsDrawer {{ background: {_t('#1b1c20', '#f4f4f7')}; }}")
        self._logs_btn.setStyleSheet(
            "QPushButton#logsToggle { padding: 0 10px; border-radius: 6px;"
            f" border: 1px solid {_t('#333438', '#d4d4da')};"
            f" background: {_t('#222327', '#ffffff')}; color: {_t('#a1a1aa', '#52525b')};"
            " font-size: 12px; font-weight: 600; }"
            f"QPushButton#logsToggle:hover {{ color: {_t('#f4f4f5', '#18181b')}; }}"
            f"QPushButton#logsToggle:checked {{ border-color: {acc};"
            f" color: {_t('#ffffff', '#18181b')};"
            f" background: {_t('#2d2e32', '#ececf1')}; }}")

    def _set_logs_open(self, open_: bool):
        """Show/hide the logs drawer. Its height is remembered; it always
        starts closed so the library opens at full height."""
        if open_ == self._logs_drawer.isVisible():
            return
        if open_:
            h = int(self.config.get("logs_drawer_h", 300) or 300)
            total = self._logs_split.height()
            h = max(160, min(h, max(160, total - 200)))
            self._logs_drawer.show()
            self._logs_split.setSizes([max(1, total - h), h])
            self.logs_page.refresh()
            self._logs_btn.setText("Logs  \u25be")
            self._logs_btn.setToolTip(tips.LOGS_HIDE)
        else:
            h = self._logs_drawer.height()
            if h >= 160:
                self.config["logs_drawer_h"] = h
                merge_save_config({"logs_drawer_h": h})
            self._logs_drawer.hide()
            # Nothing to tail into while closed; refresh() restarts it on open.
            self.logs_page._stop_watcher()
            self._logs_btn.setText("Logs  \u25b4")
            self._logs_btn.setToolTip(tips.LOGS_SHOW)
        if self._logs_btn.isChecked() != open_:
            self._logs_btn.blockSignals(True)
            self._logs_btn.setChecked(open_)
            self._logs_btn.blockSignals(False)

    def _restore_last_view(self):
        """Restore the view the user had open last time. Falls back to Library."""
        last_view = self.config.get("last_view", "library")
        last_cat  = self.config.get("last_category_id")
        if last_view == "tools":
            self._show_tools()
            return
        if last_view == "history":
            self._show_history()
            return
        if last_view == "category" and last_cat is not None:
            # Look up the category's current name (names can be renamed but ids are stable)
            try:
                con = db_con()
                cur = con.execute("SELECT id, name FROM categories WHERE id = ?", (int(last_cat),))
                row = cur.fetchone()
                con.close()
            except Exception:
                row = None
            if row:
                self._show_category(row[0], row[1])
                return
        # Default — also covers the "settings was the last view" case
        self._show_library()

    def _active_grid(self):
        """The card grid the shared top-bar controls (search, hidden toggle)
        act on: the Tools page when it's showing, else the Library page.
        Settings/Logs aren't grids, so those fall back to Library."""
        w = self.stack.currentWidget()
        return w if isinstance(w, LibraryPage) else self.library_page

    def _grid_nouns(self, grid):
        """(page_noun, item_noun) for top-bar strings. Library keeps its
        established wording ('library' page / 'games' items); Tools is 'tools'
        for both."""
        if grid is self.tools_page:
            return ("tools", "tools")
        return ("library", "games")

    def _sync_topbar_hidden(self, grid):
        """Sync the eye button + search placeholder to a grid's own
        _show_hidden state (each grid tracks it independently). Signals are
        blocked so setting the checkbox doesn't re-fire the toggle handler."""
        page_noun, item_noun = self._grid_nouns(grid)
        checked = bool(grid._show_hidden)
        self._show_hidden_btn.blockSignals(True)
        self._show_hidden_btn.setChecked(checked)
        self._show_hidden_btn.blockSignals(False)
        if checked:
            self._show_hidden_btn.setIcon(ph_icon("eye", 20))
            self._show_hidden_btn.setToolTip(tips.back_to(page_noun))
            self.search_box.setPlaceholderText(f"Search hidden {item_noun}…")
        else:
            self._show_hidden_btn.setIcon(ph_icon("eye-slash", 20))
            self._show_hidden_btn.setToolTip(tips.show_hidden(item_noun))
            self.search_box.setPlaceholderText(f"Search {item_noun}…")

    def _enter_grid(self, grid, cat):
        """On page switch: point the shared search box at the target grid's own
        filter text, sync the hidden toggle, and reflow. Tools always passes
        cat=None (flat grid, never wired to categories)."""
        self._sync_topbar_hidden(grid)
        self.search_box.blockSignals(True)
        self.search_box.setText(grid._current_filter_text)
        self.search_box.blockSignals(False)
        grid._apply_filter(grid._current_filter_text, cat)

    def _on_search(self, text: str):
        # Save edits on the originating page immediately. Only painting
        # the results waits for the debounce timer.
        page = self.stack.currentWidget()
        if page is self.history_page:
            page.set_filter(text, refresh=False)
        else:
            page._current_filter_text = text
        self._search_timer.start()

    def _run_active_search(self):
        if self.stack.currentWidget() is self.history_page:
            self.history_page.set_filter(self.search_box.text())
            return
        grid = self._active_grid()
        cat = self._active_cat_id if grid is self.library_page else None
        grid._apply_filter(self.search_box.text(), cat)

    def _apply_hidden_btn_style(self, accent: str):
        """Build the eye-button stylesheet using the current accent color and theme."""
        ac = QColor(accent)
        is_light = _current_theme() == "light"
        if is_light:
            icon_col   = "#52525b"
            bg_hover   = "#e4e4e8"
            bg_active  = QColor(
                ac.red()   + (255 - ac.red())   * 7 // 8,
                ac.green() + (255 - ac.green()) * 7 // 8,
                ac.blue()  + (255 - ac.blue())  * 7 // 8,
            ).name()
        else:
            icon_col   = "#71717a"
            bg_hover   = _tint("#3d3d42")
            bg_active  = QColor(ac.red() // 5, ac.green() // 5, ac.blue() // 5).name()

        # Re-render icon with correct color for current theme
        checked = self._show_hidden_btn.isChecked()
        icon_name = "eye" if checked else "eye-slash"
        self._show_hidden_btn.setIcon(ph_icon(icon_name, 20, accent if checked else icon_col))

        if checked:
            bg_active = QColor(ac.red() // 5, ac.green() // 5, ac.blue() // 5).name()
            self._show_hidden_btn.setStyleSheet(
                f"QPushButton#iconBtn:checked {{ background: {bg_active}; border: 1px solid {accent}; color: {accent}; }}"
                f"QPushButton#iconBtn:checked:hover {{ background: {bg_hover}; border: 1px solid {accent}; color: {accent}; }}"
            )
        else:
            self._show_hidden_btn.setStyleSheet("")

    def _on_toggle_show_hidden(self, checked: bool):
        """Toggle the active grid between normal and hidden view. The eye
        button is a single shared control; it acts on whichever grid is
        showing, and each grid keeps its own _show_hidden state."""
        grid = self._active_grid()
        grid._show_hidden = checked
        page_noun, item_noun = self._grid_nouns(grid)
        if checked:
            self._show_hidden_btn.setIcon(ph_icon("eye", 20))
            self._show_hidden_btn.setToolTip(tips.back_to(page_noun))
            self.search_box.setPlaceholderText(f"Search hidden {item_noun}…")
        else:
            self._show_hidden_btn.setIcon(ph_icon("eye-slash", 20))
            self._show_hidden_btn.setToolTip(tips.show_hidden(item_noun))
            self.search_box.setPlaceholderText(f"Search {item_noun}…")
        cat = self._active_cat_id if grid is self.library_page else None
        grid._apply_filter(self.search_box.text(), cat)

    def _settle_prefix_conflict(self, con, new_id: int, gname: str,
                                new_pfx: str, old_pfx: str,
                                exe_filename: str, store_key: str, tag: str) -> str:
        """A just-added entry has two prefixes: new_pfx, which the installer
        just filled and which is already pinned, and old_pfx, an earlier prefix
        that may hold saves. Ask which to keep, move the other to the trash,
        and keep exe_path / install_dir pointing at real files. Returns the
        status-bar message.

        Shared by the archive-restore and name-scan passes of _add_game. Both
        used to hard-delete the loser with shutil.rmtree, and "Use Old" could
        trash the very prefix the entry's exe lived in, leaving it unlaunchable.
        Callers guarantee old_pfx belongs to no live entry (_live_prefix_claims).

        Closing the dialog (Esc) keeps the new prefix and touches nothing."""
        row = con.execute("SELECT exe_path, install_dir FROM games WHERE id=?",
                          (new_id,)).fetchone()
        exe  = ((row[0] if row else "") or "").strip()
        inst = ((row[1] if row else "") or "").strip()

        # When the installer put the exe inside the new prefix, "Use Old" only
        # works if the old prefix has the same file at the same place.
        exe_in_new = _path_within(exe, new_pfx)
        exe_in_old = ""
        if exe_in_new:
            _cand = _remap_prefix_path(exe, new_pfx, old_pfx)
            if _cand and Path(_cand).is_file():
                exe_in_old = _cand
        can_use_old = (not exe_in_new) or bool(exe_in_old)

        identities = {p: _identity(p) for p in (new_pfx, old_pfx)}

        def trash_unused(path):
            if not identities[path] or _identity(path) != identities[path]:
                return "failed"
            return _trash_or_delete_path(path)

        _head = (f"<b>{gname}</b> has two Wine prefixes:<br><br>"
                 f"<b>New</b> — fresh install (game files):<br>"
                 f"<code>{new_pfx}</code><br><br>"
                 f"<b>Old</b> — previous data (may contain saves):<br>"
                 f"<code>{old_pfx}</code><br><br>")
        if can_use_old:
            box = NAGOMessageBox(
                "warning", "Two Prefixes Found",
                _head + "The one you don't keep is moved to the trash.",
                parent=self, buttons=("Use Old", "Use New"), default_button="Use New")
        else:
            box = NAGOMessageBox(
                "warning", "Two Prefixes Found",
                _head + "The executable is inside the new prefix and isn't in the old "
                        "one, so the new prefix has to be used. Move the old one to "
                        "the trash, or leave it on disk?",
                parent=self, buttons=("Leave Old on Disk", "Trash Old"),
                default_button="Leave Old on Disk")

        if not box.exec():
            _NAGOLog.session(f"[add-game] {tag}: dialog closed — kept new prefix, "
                             f"left old untouched: {old_pfx}")
            return f"Kept new prefix for {gname}"
        choice = box.result_label()

        if choice == "Use Old":
            if not identities[old_pfx] or identities[old_pfx] != _identity(old_pfx):
                return "Prefix changed. Both folders kept."
            updated = con.execute("UPDATE games SET prefix_path=? WHERE id=?", (old_pfx, new_id))
            if updated.rowcount != 1:
                con.rollback()
                return "Entry changed. Both folders kept."
            if exe_in_old:
                con.execute("UPDATE games SET exe_path=? WHERE id=?", (exe_in_old, new_id))
                _NAGOLog.session(f"[add-game] {tag}: exe_path remapped into old prefix: {exe_in_old}")
            if _path_within(inst, new_pfx):
                _inst_old = _remap_prefix_path(inst, new_pfx, old_pfx)
                if _inst_old and Path(_inst_old).is_dir():
                    con.execute("UPDATE games SET install_dir=? WHERE id=?", (_inst_old, new_id))
            con.commit()
            if trash_unused(new_pfx) == "failed":
                return "Using the old prefix. New folder kept on disk."
            return f"Kept old prefix for {gname}"

        if choice in ("Use New", "Trash Old"):
            how = trash_unused(old_pfx)
            if how == "failed":
                return "Using the new prefix. Old folder kept on disk."
            _NAGOLog.session(f"[add-game] {tag}: moved old prefix to Trash: {old_pfx}")
        else:
            _NAGOLog.session(f"[add-game] {tag}: kept new prefix, left old on disk: {old_pfx}")

        # Restore archived playtime if the earlier pass didn't write it
        _cur_pt = con.execute("SELECT playtime_minutes FROM games WHERE id=?",
                              (new_id,)).fetchone()
        if not _cur_pt or (_cur_pt[0] or 0) == 0:
            _arc_pt = con.execute("""
                SELECT playtime_minutes, last_played
                FROM playtime_archive
                WHERE ((exe_filename != '' AND exe_filename=?)
                       OR (store_key != '' AND store_key=?))
                  AND game_type IN ('proton', 'gog')
                ORDER BY archived_at DESC, id DESC LIMIT 1
            """, (exe_filename or "", store_key or "")).fetchone()
            if _arc_pt and (_arc_pt[0] or 0) > 0:
                con.execute(
                    "UPDATE games SET playtime_minutes=?, last_played=? WHERE id=?",
                    (_arc_pt[0], _arc_pt[1], new_id))
                con.commit()
                _NAGOLog.session(f"[add-game] {tag}: restored playtime "
                                 f"{_arc_pt[0]}m for {gname}")
        return f"Kept new prefix for {gname}"

    def _add_game(self):
        # Location-based classification: adding from the Tools page adds a
        # tool; anywhere else adds a game.
        _as_tool = self.stack.currentWidget() is self.tools_page
        dlg = GameDialog(self.config, parent=self, as_tool=_as_tool)
        _accepted = dlg.exec() == QDialog.DialogCode.Accepted
        # The modal grabbed input; if the mouse left while it was up, the
        # button never received Leave and :hover sticks. Clear it either way.
        self._resync_hover(self.add_btn)
        if _accepted:
            QTimer.singleShot(0, self._prefix_stats.refresh_list)
            d = dlg.result_data
            # The Steam store-URL autofill that used to live here is gone: the
            # URL is derived in GameCard's context menu from the appid, so
            # persisting a copy at add time wrote a value nothing reads and
            # left older rows (added before the autofill existed) permanently
            # without one. Non-Steam types still store whatever the user typed.
            d["store_url"] = (d.get("store_url") or "").strip()
            con = db_con()
            try:
                con.execute("""
                    INSERT INTO games (name, exe_path, game_type, proton_path,
                                       umu_enabled, umu_gameid, umu_store,
                                       launch_args, env_vars, vn_jp_locale,
                                       use_wined3d, use_wow64, use_wayland,
                                       no_esync, no_fsync, no_ntsync,
                                       legacy_mediaconv, video_decode_mode,
                                       pre_launch_cmd, post_exit_cmd,
                                       auto_backup, use_ludusavi,
                                       gamescope_enabled,
                                       upscale_enabled, upscale_model, upscale_crop,
                                       hdr_enabled, hdr_monitor,
                                       gog_id,
                                       fsr4_upgrade, optiscaler_dll, fsr4_indicator,
                                       install_dir, store_url, is_tool,
                                       tool_dpi, use_comet, steam_opts, use_nwjs,
                                       sort_pos, added_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                            ?, ?, ?, ?,
                            ?, ?,
                            ?, ?, ?,
                            (SELECT COALESCE(MAX(sort_pos), 0) + 1 FROM games),
                            datetime('now'))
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
                      d.get("hdr_enabled", 0), d.get("hdr_monitor", ""),
                      d.get("gog_id", ""),
                      d.get("fsr4_upgrade", ""), d.get("optiscaler_dll", ""), d.get("fsr4_indicator", 0),
                      d.get("install_dir", ""), d.get("store_url", ""),
                      d.get("is_tool", 0),
                      d.get("tool_dpi", 0), d.get("use_comet", 0),
                      d.get("steam_opts", ""), d.get("use_nwjs", 0)))
                con.commit()
                new_id = con.execute("SELECT last_insert_rowid()").fetchone()[0]
                con.execute("UPDATE games SET legacy_dx=? WHERE id=?",
                            (d.get("legacy_dx", 0), new_id))
                con.commit()
                # Remember whether this entry belongs to the Tools grid so the
                # post-add view switch lands on the page that shows it.
                self._added_is_tool = bool(d.get("is_tool", 0))

                # Wine Prefix dropdown (Add Tool): an explicit existing-prefix
                # choice is pinned immediately, before ANY of the tmp-prefix
                # rename / canonical-pin / archive-restore / orphan-scan logic
                # below can run — all four of those are guarded off when this
                # is set, since they exist to give a row ITS OWN prefix, which
                # is exactly what an explicit share overrides. Run in Prefix
                # installs straight into the chosen prefix, so no temp prefix
                # exists here; if the dropdown changed AFTER an install,
                # GameDialog._save already asked which prefix to keep.
                _prefix_override_path = (d.get("_prefix_dropdown_choice") or "").strip()
                _prefix_override_applied = bool(_prefix_override_path)
                if _prefix_override_applied:
                    try:
                        con.execute(
                            "UPDATE games SET prefix_path=?, prefix_owned=0 WHERE id=?",
                            (_prefix_override_path, new_id))
                        con.commit()
                        _NAGOLog.session(
                            f"[add-game] pinned shared prefix for tool: {_prefix_override_path}")
                    except Exception as _pe:
                        _NAGOLog.session(f"[warn] _add_game: failed to pin shared prefix_path for game {new_id}: {_pe}")
                _NAGOLog.session(
                    f'[add-game] "{d["name"]}"'
                )
                _NAGOLog.session(
                    f'  exe={d["exe_path"]}'
                )
                _NAGOLog.session(
                    f'  install_dir={d.get("install_dir", "") or "(none)"}'
                )

                # If a cover was picked before saving, rename it from _0 to _<real_id>
                pending = d.get("pending_cover_path", "")
                if pending and Path(pending).exists():
                    name   = d["name"]
                    slug   = slugify(name)
                    ext    = Path(pending).suffix or ".png"
                    final  = ART_PATH / f"{slug}_{new_id}{ext}"
                    Path(pending).rename(final)
                    con.execute("UPDATE games SET cover_path=? WHERE id=?",
                                (str(final), new_id))
                    con.commit()

                # Hero art + banner framing picked in the Add dialog.
                _ph = d.get("pending_hero_path", "")
                if _ph and _ph != "__cleared__" and Path(_ph).exists():
                    _hfinal = ART_PATH / "heroes" / f"{slugify(d['name'])}_{new_id}.jpg"
                    Path(_ph).replace(_hfinal)
                    con.execute("UPDATE games SET hero_path=? WHERE id=?",
                                (str(_hfinal), new_id))
                for _k, _v in (d.get("pending_src") or {}).items():
                    if _k in ("cover", "hero", "icon"):
                        con.execute(f"UPDATE games SET {_k}_src=? WHERE id=?", (_v or "", new_id))
                # Icon picked in the Add dialog (History list).
                _pi = d.get("pending_icon_path", "")
                if _pi and _pi != "__cleared__" and Path(_pi).exists():
                    _ifinal = ART_PATH / "icons" / f"{slugify(d['name'])}_{new_id}.png"
                    Path(_pi).replace(_ifinal)
                    con.execute("UPDATE games SET icon_path=? WHERE id=?",
                                (str(_ifinal), new_id))
                if d.get("banner_zoom") is not None:
                    con.execute("UPDATE games SET banner_zoom=?, banner_pos=?, banner_pos_x=? "
                                "WHERE id=?",
                                (d.get("banner_zoom"), d.get("banner_pos", 50.0),
                                 d.get("banner_pos_x", 50.0), new_id))
                con.commit()

                # If a cover download was still in flight when Save was pressed,
                # reconnect the live worker to apply the cover once it finishes.
                cover_worker = d.get("cover_worker")
                if cover_worker is not None:
                    _slug = slugify(d["name"])
                    _nid  = new_id
                    def _bg_cover_done(_gid_ignored: int, path: str,
                                       slug=_slug, nid=_nid, wref=cover_worker):
                        try:
                            ART_PATH.mkdir(parents=True, exist_ok=True)
                            ext   = Path(path).suffix or ".png"
                            final = ART_PATH / f"{slug}_{nid}{ext}"
                            if Path(path).exists() and Path(path) != final:
                                Path(path).rename(final)
                            _con = db_con()
                            _con.execute("UPDATE games SET cover_path=? WHERE id=?",
                                         (str(final), nid))
                            _con.commit()
                            _con.close()
                            for g in self._all_games:
                                if g["id"] == nid:
                                    g["cover_path"] = str(final)
                                    break
                            self._refresh_single_cover(nid, str(final))
                            self.status_message.emit("Cover saved!")
                        except Exception as e:
                            _NAGOLog.session(f"[warn] _add_game bg cover: {e}")
                        finally:
                            self._single_cover_workers.discard(wref)
                    cover_worker.cover_downloaded.connect(_bg_cover_done)
                    cover_worker.finished.connect(cover_worker.deleteLater)
                    self._single_cover_workers.add(cover_worker)

                # If a tmp prefix was created via Run in Prefix before saving,
                # rename it to the canonical slug_id path and persist it.
                # _installed_pfx tracks the resulting path so the prefix restore
                # block below knows a fresh install prefix already exists.
                _installed_pfx = ""
                tmp_pfx = d.get("tmp_prefix_path", "")
                if tmp_pfx and Path(tmp_pfx).exists() and not _prefix_override_applied:
                    real_pfx = derive_prefix_path(d["name"], new_id)
                    try:
                        Path(tmp_pfx).rename(real_pfx)
                        con.execute("UPDATE games SET prefix_path=? WHERE id=?",
                                    (str(real_pfx), new_id))
                        # exe_path may point INSIDE the prefix just renamed — a
                        # Proton install writes the program into drive_c, and
                        # Stage 3a auto-fills exactly such a path. Remap it or
                        # the entry launches nothing. Only on a successful
                        # rename; the except branch keeps tmp_pfx, still valid.
                        _new_exe = _remap_prefix_path(d.get("exe_path", ""),
                                                      tmp_pfx, str(real_pfx))
                        if _new_exe:
                            con.execute("UPDATE games SET exe_path=? WHERE id=?",
                                        (_new_exe, new_id))
                            # Keep the in-memory row in sync — it feeds the
                            # playtime-archive lookup further down.
                            d["exe_path"] = _new_exe
                            _NAGOLog.session(
                                f"[add-game] exe_path remapped into renamed prefix: {_new_exe}")
                        # install_dir was derived FROM that in-prefix exe
                        # (_auto_populate_install_dir), so it points into the
                        # tmp prefix too — remap it the same way or the DB
                        # keeps a dead folder path that Edit (Proton) never
                        # surfaces, so the user could never see or fix it.
                        _new_inst = _remap_prefix_path(d.get("install_dir", ""),
                                                       tmp_pfx, str(real_pfx))
                        if _new_inst:
                            con.execute("UPDATE games SET install_dir=? WHERE id=?",
                                        (_new_inst, new_id))
                            d["install_dir"] = _new_inst
                            _NAGOLog.session(
                                f"[add-game] install_dir remapped into renamed prefix: {_new_inst}")
                        con.commit()
                        _installed_pfx = str(real_pfx)
                        _NAGOLog.session(f"[add-game] tmp prefix renamed: {tmp_pfx} → {real_pfx}")
                    except Exception as e:
                        # Rename failed (e.g. cross-device) — keep tmp path as-is
                        con.execute("UPDATE games SET prefix_path=? WHERE id=?",
                                    (tmp_pfx, new_id))
                        con.commit()
                        _installed_pfx = tmp_pfx
                        _NAGOLog.session(f"[warn] _add_game: prefix rename failed, keeping tmp path {tmp_pfx}: {e}")

                # No tmp prefix (normal Add) — pin the canonical prefix path now
                # so every later read is direct (no scan) and rename-proof; the
                # folder itself is bootstrapped by umu on first launch. Skipped
                # for native/steam (no Wine prefix) and when a tmp prefix already
                # set the path above. The archive-restore/orphan passes below may
                # still override this with a recovered prefix, which is correct.
                if not _installed_pfx and not _prefix_override_applied and d["game_type"] in ("proton", "gog"):
                    _canon_pfx = str(derive_prefix_path(d["name"], new_id))
                    try:
                        con.execute("UPDATE games SET prefix_path=? WHERE id=?",
                                    (_canon_pfx, new_id))
                        con.commit()
                        _NAGOLog.session(f"[add-game] pinned prefix path: {_canon_pfx}")
                    except Exception as _pe:
                        _NAGOLog.session(f"[warn] _add_game: failed to pin prefix_path for game {new_id}: {_pe}")

                # Import Steam playtime immediately for Steam-type games
                if d["game_type"] == "steam" and d.get("exe_path"):
                    minutes = steam_playtime_for_appid(
                        d["exe_path"].strip(),
                        api_key=self.config.get("steam_api_key", "")
                    )
                    if minutes > 0:
                        con.execute("UPDATE games SET playtime_minutes=? WHERE id=?",
                                    (minutes, new_id))
                        con.commit()

                # ── Playtime archive restore ───────────────────────────────────
                _gt      = d["game_type"]
                _exe     = d.get("exe_path", "")
                _store   = d.get("umu_store", "") or ""
                _gname   = d["name"]
                # Same derivation the delete path archived under. Empty for any
                # game without a store-issued unique id (native/proton/no-store),
                # which the `store_key != ''` guards below then skip.
                _archive_key = _archive_store_key(_gt, _exe, d.get("gog_id", ""))

                # All types restore silently — playtime, last session, last
                # played and settings. No prompt: removing and re-adding a game
                # is unambiguous intent to restore its history. A game found
                # in History comes back with its playtime, launch args and env
                # vars, and leaves History.
                _restore = (None if d.get("is_tool") else restore_from_history(
                    con, new_id, _gt, _archive_key, _exe, _gname, d))
                self._hist_restored = bool(_restore)
                if _restore:
                    self._set_status(f"Restored {_gname} from History")
                    _NAGOLog.session(f"[add-game] {_gname} restored from History")
                    self._history_changed()
                    # Restore categories — match by name, skip any that no longer exist
                    _arc_cats = _restore["category_names"].strip()
                    if _arc_cats:
                        _cat_names_to_restore = [c.strip() for c in _arc_cats.split(",") if c.strip()]
                        if _cat_names_to_restore:
                            _existing_cats = {c["name"]: c["id"] for c in db_get_categories()}
                            _restore_ids = [_existing_cats[n] for n in _cat_names_to_restore if n in _existing_cats]
                            if _restore_ids:
                                db_set_game_categories(new_id, _restore_ids)

                # ── Prefix restore ─────────────────────────────────────────────
                _prefix_restore_msg = ""
                # For Proton/GOG games, try to match an archived prefix.
                # Matching strategy:
                #   store_key (gog_id) first — unique by contract — then
                #   exe_filename. Both match the runtime family (proton/gog),
                #   not the exact type: a prefix archived under 'gog' is the
                #   same Wine prefix when the game comes back as 'proton'.
                # Stage 1: strip articles, slugify, exact name compare → silent restore
                #          EXCEPTION: if an installer prefix also exists, show conflict
                #          dialog instead of silently restoring (see below).
                # Stage 2: fuzzy ratio >= 0.85 → prompt user
                if _gt in ("proton", "gog"):
                    import difflib, re as _re

                    def _norm(s: str) -> str:
                        s = _re.sub(r"^(the|a|an)\s+", "", s.strip().lower())
                        return slugify(s).lower()

                    _norm_new = _norm(_gname)
                    _exe_filename = Path(_exe).name if _exe else ""
                    # Was `umu_store` — the store NAME, which is "gog" for every
                    # GOG game. Against archive rows holding a numeric gog_id it
                    # matched nothing (GOG prefixes never came back), and for
                    # Proton+GOG rows it matched ALL of them (wrong game's data).
                    _store_key_new = _archive_key

                    _candidates = []
                    if _store_key_new:
                        _candidates = con.execute("""
                            SELECT game_name, prefix_path FROM playtime_archive
                            WHERE store_key=? AND store_key != ''
                              AND game_type IN ('proton', 'gog') AND prefix_path != ''
                            ORDER BY archived_at DESC, id DESC
                        """, (_store_key_new,)).fetchall()
                    if not _candidates and _exe_filename:
                        _candidates = con.execute("""
                            SELECT game_name, prefix_path FROM playtime_archive
                            WHERE exe_filename=? AND game_type IN ('proton', 'gog')
                              AND prefix_path != ''
                            ORDER BY archived_at DESC, id DESC
                        """, (_exe_filename,)).fetchall()

                    # Prefixes another live entry is using are never offered,
                    # restored or deleted below. Both passes match old prefixes
                    # by name or exe only; without this check a second entry
                    # whose name slugified the same (e.g. "DOOM (1993)" and
                    # "DOOM 1993") silently shared the first one's prefix, and
                    # the conflict dialog's "Use New" hard-deleted it.
                    _live_ids, _live_paths = _live_prefix_claims(new_id)

                    def _usable(p: str) -> bool:
                        return (bool(p) and Path(p).is_dir()
                                and not _prefix_is_claimed(p, _live_ids, _live_paths))

                    # Initialised here so the filesystem fallback below can read
                    # them even when _candidates is empty.
                    _arc_match_path = ""
                    _arc_match_name = ""
                    if _candidates and not _prefix_override_applied:
                        # Find the best matching archived prefix that exists on disk

                        # Stage 1 — exact slug match
                        for _cname, _cpath in _candidates:
                            if not _usable(_cpath):
                                continue
                            if _norm(_cname) == _norm_new:
                                _arc_match_path = _cpath
                                _arc_match_name = _cname
                                break

                        # Stage 2 — fuzzy fallback (ratio >= 0.85)
                        if not _arc_match_path:
                            for _cname, _cpath in _candidates:
                                if not _usable(_cpath):
                                    continue
                                _ratio = difflib.SequenceMatcher(
                                    None, _norm(_cname), _norm_new).ratio()
                                if _ratio >= 0.85:
                                    _arc_match_path = _cpath
                                    _arc_match_name = _cname
                                    break

                        if _arc_match_path:
                            # ── Conflict: installer prefix + archived prefix both exist ──
                            # The user just ran the installer (fresh game install lives in
                            # _installed_pfx) AND there is an old prefix with potential
                            # saves. We cannot merge — ask which one to keep.
                            if _installed_pfx and Path(_installed_pfx).exists() \
                                    and _norm_prefix_path(_arc_match_path) != _norm_prefix_path(_installed_pfx):
                                _prefix_restore_msg = self._settle_prefix_conflict(
                                    con, new_id, _gname, _installed_pfx, _arc_match_path,
                                    _exe_filename, _store_key_new, "conflict")

                            else:
                                # No installer prefix — normal silent/prompted restore
                                if _arc_match_path == _installed_pfx:
                                    # Archive points at same path we just renamed to — already correct
                                    _prefix_restore_msg = f"Prefix restored for {_gname}"
                                else:
                                    # Determine if this was a stage-1 (exact) or stage-2 (fuzzy) match
                                    _is_exact = any(
                                        _norm(c[0]) == _norm_new and c[1] == _arc_match_path
                                        for c in _candidates
                                    )
                                    if _is_exact:
                                        con.execute("UPDATE games SET prefix_path=? WHERE id=?",
                                                    (_arc_match_path, new_id))
                                        con.commit()
                                        _prefix_restore_msg = f"Prefix restored for {_gname}"
                                    else:
                                        # Fuzzy — prompt user
                                        _box = NAGOMessageBox(
                                            "question",
                                            "Restore Prefix?",
                                            f"Found a prefix that might belong to <b>{_gname}</b>:<br><br>"
                                            f"Previous name: <b>{_arc_match_name}</b><br>"
                                            f"<code>{_arc_match_path}</code><br><br>"
                                            f"Restore it for this game?",
                                            parent=self,
                                            buttons=("Restore", "Skip"),
                                            default_button="Skip",
                                        )
                                        _box.exec()
                                        if _box.result_label() == "Restore":
                                            con.execute("UPDATE games SET prefix_path=? WHERE id=?",
                                                        (_arc_match_path, new_id))
                                            con.commit()
                                            _prefix_restore_msg = f"Prefix restored for {_gname}"

                    # ── Prefix name scan ─────────────────────────────────────────────
                    # Runs for proton/gog entries on Add-Game Save. Looks for an
                    # existing prefix folder with the same name slug that no live
                    # entry uses (a game you removed whose archive row is gone, or a
                    # temp prefix kept from a cancelled Add). Excludes the paths
                    # already handled above. Name-only is a weak match, so nothing
                    # happens silently:
                    #   • new install prefix exists → "which one?" (_settle_prefix_conflict)
                    #   • no new install prefix     → "reuse it?" prompt
                    _pfx_root    = get_prefixes_root()
                    _slug_new_fs = slugify(_gname).lower()
                    _already_handled = {_norm_prefix_path(p)
                                        for p in [_installed_pfx, _arc_match_path] if p}
                    try:
                        _disk_orphans = sorted(
                            [_p for _p in _pfx_root.iterdir()
                             if _p.is_dir()
                             and _prefix_folder_slug(_p.name).lower() == _slug_new_fs
                             and _norm_prefix_path(_p) not in _already_handled
                             and not _prefix_is_claimed(_p, _live_ids, _live_paths)],
                            key=lambda _p: _p.stat().st_mtime,
                            reverse=True,   # most-recently-modified first
                        )
                    except OSError:
                        _disk_orphans = []
                    if _disk_orphans and not _prefix_override_applied:
                        _disk_old = str(_disk_orphans[0])
                        if _installed_pfx and Path(_installed_pfx).exists():
                            # Two prefixes on disk — user must pick one. Only the one
                            # shown is ever touched; other slug matches are left alone.
                            _prefix_restore_msg = self._settle_prefix_conflict(
                                con, new_id, _gname, _installed_pfx, _disk_old,
                                _exe_filename, _store_key_new, "pfx-scan")
                        elif not _arc_match_path:
                            # No new install prefix. Skipped when the archive pass
                            # already matched a prefix — this orphan is then a
                            # secondary stale dir that isn't needed.
                            _box = NAGOMessageBox(
                                "question",
                                "Reuse Existing Prefix?",
                                f"Found a Wine prefix with the same name as <b>{_gname}</b> "
                                f"that no entry is using:<br><br>"
                                f"<code>{_disk_old}</code><br><br>"
                                f"Reuse it (keeps whatever is installed and saved in it), "
                                f"or start with a fresh prefix? A fresh prefix leaves this "
                                f"one on disk untouched.",
                                parent=self,
                                buttons=("Fresh Prefix", "Reuse"),
                                default_button="Reuse",
                            )
                            if _box.exec() and _box.result_label() == "Reuse":
                                con.execute("UPDATE games SET prefix_path=? WHERE id=?",
                                            (_disk_old, new_id))
                                con.commit()
                                _NAGOLog.session(
                                    f"[add-game] pfx-scan: reused orphan prefix "
                                    f"for {_gname}: {_disk_old}"
                                )
                                _prefix_restore_msg = f"Prefix restored for {_gname}"

                if _restore and _restore.get("save_prefix"):
                    remap_saved_paths(con, new_id, _restore["save_prefix"])
                    con.commit()
            finally:
                con.close()
            # Insert the new card in-place — no full rebuild, no flash.
            # Re-query the saved row so we get DB-generated fields (added_at, sort_pos).
            _con2 = db_con()
            _row = _con2.execute("SELECT * FROM games WHERE id=?", (new_id,)).fetchone()
            _cols = [desc[0] for desc in _con2.execute("SELECT * FROM games LIMIT 0").description]
            _con2.close()
            if _row:
                new_game = dict(zip(_cols, _row))
                # Route the in-place card insert to the grid that actually shows
                # this entry — a tool goes to the Tools page, not the Library.
                lp = self.tools_page if new_game.get("is_tool") else self.library_page
                lp._all_games.append(new_game)
                # Seed from the DB, not an empty set — the playtime-archive
                # restore above may have just written this game's categories,
                # and an empty in-memory set would hide it from those category
                # views until the next full reload.
                lp._game_cats[new_id] = set(db_get_game_categories(new_id))
                card = lp._make_card(new_game)
                card.setVisible(False)
                lp._cards[new_id] = card
                # Load cover if one was saved (pending cover already renamed above)
                cover = new_game.get("cover_path", "")
                if cover and Path(cover).exists():
                    lp._refresh_single_cover(new_id, cover)
            # Land the new entry where the user already is instead of yanking
            # the view: a tool stays on Tools; a game added from a category
            # view is auto-assigned that category and the view stays; a game
            # added from the Library root (or anywhere else) shows the Library.
            # _show_* re-applies the filter, which reflows the grid and makes
            # the new card visible. No rebuild needed.
            if new_id is not None and self._added_is_tool:
                self._show_tools()
            elif (new_id is not None
                  and self.stack.currentWidget() is self.library_page
                  and self._active_cat_id):
                # MERGE with existing assignments — the playtime-archive
                # restore may have already re-attached this game's old
                # categories, and db_set_game_categories replaces wholesale.
                _cats = db_get_game_categories(new_id)
                if self._active_cat_id not in _cats:
                    db_set_game_categories(new_id, _cats + [self._active_cat_id])
                self.library_page._game_cats[new_id] = set(_cats) | {self._active_cat_id}
                self._show_category(self._active_cat_id, self._page_name)
            else:
                self._show_library()
            if _prefix_restore_msg:
                self._set_status(_prefix_restore_msg)
            elif getattr(self, "_hist_restored", False):
                self._set_status(f"Restored {d['name']} from History")
            else:
                self._set_status(f"Added: {d['name']}")

    def _keepawake_running_games(self) -> list:
        """Game dicts currently running in either grid (Popen-tracked or
        Steam-watched), for _ControllerKeepAwake."""
        out = []
        for page in (self.library_page, self.tools_page):
            ids = set(getattr(page, "_running_games", {}))
            ids |= {e[0] for e in getattr(page, "_steam_watched", {}).values()}
            if ids:
                out += [g for g in getattr(page, "_all_games", []) if g.get("id") in ids]
        return out

    def _on_config_saved(self, cfg: dict):
        old_width  = self.config.get("card_width",   theme.CARD_W)
        old_accent = self.config.get("accent_color", DEFAULT_ACCENT)
        old_theme  = self.config.get("theme", "dark")
        old_pfx    = (self.config.get("prefixes_path") or "").strip()
        old_hover_details = bool(self.config.get("card_hover_details", True))
        self.config = cfg
        if (cfg.get("prefixes_path") or "").strip() != old_pfx:
            # New prefixes folder: re-read the list (measures what's new).
            self._prefix_stats.refresh_list()
        self.library_page.update_config(cfg)
        self.tools_page.update_config(cfg)

        width_changed  = cfg.get("card_width",   theme.CARD_W)          != old_width
        accent_changed = cfg.get("accent_color", DEFAULT_ACCENT)  != old_accent
        theme_changed  = cfg.get("theme", "dark")                 != old_theme

        if width_changed or accent_changed or theme_changed:
            # _apply_stylesheet also calls _apply_palette — handles theme switch
            _apply_stylesheet(QApplication.instance(), cfg)
            # Proton count pill uses pillState property — refresh it
            self.settings_page._refresh_count_pill_theme()
            # Accent swatch rings depend on theme — re-style so the selected
            # swatch doesn't keep a stale border color after a theme switch.
            self.settings_page._refresh_swatch_borders()
            self._restyle_logs_drawer()
            self.logs_page.restyle()
            self._refresh_add_icon()
            self._style_page_count()
            self._style_secondary_nav()


        if (accent_changed or theme_changed) and not width_changed:
            # Update hover overlay accent on all existing cards without rebuilding
            new_accent = cfg.get("accent_color", DEFAULT_ACCENT)
            for _g in (self.library_page, self.tools_page):
                for card in _g._cards.values():
                    card.update_accent(new_accent)
                # Propagate accent to drop containers so indicator lines stay in sync
                _g.container.set_accent(new_accent)
            self._apply_hidden_btn_style(new_accent)
            self._cat_container.set_accent(new_accent)
            self._style_secondary_nav()


        # Apply play button + rating visibility to all cards immediately
        show_play = bool(cfg.get("show_play_button", True))
        show_rating = bool(cfg.get("show_rating", True))
        hover_details = bool(cfg.get("card_hover_details", True))
        _set_card_style_flags(cfg)
        for _g in (self.library_page, self.tools_page):
            for card in _g._cards.values():
                card.update_play_button(show_play)
                card.update_show_rating(show_rating)
                card.update_card_look(hover_details)
            # Smooth scrolling toggle — scroller checks the flag per wheel event
            _g._smooth.enabled = bool(cfg.get("smooth_scroll", True))

        if width_changed or hover_details != old_hover_details:
            # Cards must be rebuilt at the new size — or, for Hover details,
            # their covers recomposed with/without the baked name-fade.
            self.library_page.reload(category_id=self._active_cat_id)
            self.tools_page.reload(category_id=None)

        if theme_changed:
            # Icon colours are baked into pixmaps; redraw every live one for
            # the new theme (refresh_ph_icons), plus the inline styles that
            # bake theme colours, so no restart is needed.
            refresh_ph_icons(old_theme)
            self.settings_page.v2_restyle()
            self.history_page.v2_restyle()
        self._set_status("Settings saved")

    def _set_status(self, msg: str, warn: bool = False):
        self.status_lbl.setText(f"  {msg}")
        # Amber for something the user should fix; it stays up longer too.
        self._status_color(_t("#fbbf24", "#d97706") if warn else "")
        # One restartable timer: a stack of singleShots let an older message's
        # timer wipe a newer message early.
        self._status_timer.start(20000 if warn else 8000)

    def _status_color(self, color: str):
        ss = "QLabel#statusBar { padding-right: 100px; %s}" % (
            f"color: {color}; " if color else "")
        if self.status_lbl.styleSheet() != ss:
            self.status_lbl.setStyleSheet(ss)

    def _refresh_game_log_head(self):
        _lp = getattr(self, "logs_page", None)
        if _lp is not None and _lp.isVisible() and _lp._tabs.currentIndex() == _lp.TAB_GAME:
            _lp._read_gamelog(full=True)

    def _idle_status_text(self) -> str:
        return f"  Ready \u00b7 {self._prefix_stats.summary()}"

    def _show_idle_status(self):
        self._status_color("")
        self.status_lbl.setText(self._idle_status_text())

    def _on_prefix_stats(self):
        # Only repaint the idle line — never clobber a message on screen.
        if not self._status_timer.isActive():
            self._show_idle_status()

    def _on_game_exited(self, gid: int):
        """Re-measure just the prefix this game used, once it's closed."""
        QTimer.singleShot(0, self._maybe_show_after_game)
        # The logs drawer's Game tab rebuilds once, so the comet section
        # above the output picks up what comet logged during the session.
        _lp = getattr(self, "logs_page", None)
        if _lp is not None and _lp.isVisible() and _lp._tabs.currentIndex() == _lp.TAB_GAME:
            _lp._read_gamelog(full=True)
        self._prefix_stats.refresh_list()
        try:
            con = db_con()
            row = con.execute("SELECT * FROM games WHERE id=?", (gid,)).fetchone()
            cols = [d[0] for d in con.execute("SELECT * FROM games LIMIT 0").description]
            con.close()
        except Exception:
            return
        if not row:
            return
        game = dict(zip(cols, row))
        if game.get("game_type") in ("proton", "gog") or game.get("prefix_path"):
            try:
                self._prefix_stats.remeasure(str(resolve_prefix(game, persist=False)))
            except Exception:
                pass

    # ── Frameless window helpers ──────────────────────────────────────────────

    def _resync_hover(self, *widgets):
        """Force-clear stuck :hover state on the given widgets.

        Qt only updates hover on mouse MOTION. Two cases deliver no Leave
        event and leave WA_UnderMouse set: (1) programmatic geometry changes
        — clicking maximize shifts the buttons under a stationary cursor;
        (2) modal dialogs — input is grabbed, the mouse departs, the button
        under the old position never hears about it. Clear-only by design:
        no synthetic Enter (Qt6 Enter events need real QEnterEvent positions
        — faking them is its own bug surface). If the cursor genuinely still
        sits on the widget, the next 1px mouse move re-establishes hover.
        """
        from PyQt6.QtCore import QEvent as _QEvent
        for w in widgets:
            if w is None or not w.isVisible():
                continue
            w.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, False)
            QApplication.sendEvent(w, _QEvent(_QEvent.Type.Leave))
            w.style().unpolish(w)
            w.style().polish(w)

    def _make_win_btn(self, text: str, on_click, danger: bool = False) -> QPushButton:
        btn = QPushButton(text)
        btn.setObjectName("winCloseBtn" if danger else "winBtn")
        btn.setFixedSize(32, 36)
        btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        btn.clicked.connect(on_click)
        return btn

    def _toggle_max(self):
        if self.isMaximized():
            self.showNormal()
            self._max_btn.setText("☐")
        else:
            self.showMaximized()
            self._max_btn.setText("❐")

    def changeEvent(self, event):
        super().changeEvent(event)
        from PyQt6.QtCore import QEvent as _QEvent
        if event.type() == _QEvent.Type.WindowStateChange:
            maximized = self.isMaximized()
            self._max_btn.setText("❐" if maximized else "☐")
            # Buttons just moved under a stationary cursor — clear stuck hover
            # after Qt finishes its own state bookkeeping (same one-tick
            # deferral as the styling below).
            QTimer.singleShot(0, lambda: self._resync_hover(
                self._min_btn, self._max_btn, self._close_btn, self.add_btn,
                self.btn_settings))
            if maximized:
                # Remove translucency so the compositor clips to a plain rectangle,
                # eliminating the rounded-corner ghost outline at screen edges.
                # BG must match the active theme's __T_BG__ — resolved at
                # maximize time, not hardcoded (light theme went dark otherwise).
                _max_bg = _t(DARK_TOKENS["__T_BG__"], LIGHT_TOKENS["__T_BG__"])
                self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
                self.setStyleSheet(f"""
                    QMainWindow, QWidget#root {{
                        border-radius: 0px; background: {_max_bg}; border: none;
                    }}
                    QWidget#sidebar {{
                        border-top-left-radius: 0px;
                        border-bottom-left-radius: 0px;
                    }}
                    QWidget#topbar {{
                        border-top-right-radius: 0px;
                    }}
                    QLabel#statusBar {{
                        border-bottom-right-radius: 0px;
                    }}
                """)
            else:
                # Restore translucency and rounded corners for windowed mode.
                self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
                self.setStyleSheet("")   # let the app stylesheet take over again

    # ── Resize from window edges ──────────────────────────────────────────────

    def _install_edge_filter(self):
        """Install event filter on the app to catch mouse events anywhere in window for edge resize."""
        QApplication.instance().installEventFilter(self)

    def eventFilter(self, obj, event):
        # First Expose of this window = first frame on screen. Deferred work
        # (_after_first_frame) runs from the next event-loop turn.
        if not self.__dict__.get("_first_frame_seen") and event.type() == QEvent.Type.Expose \
                and obj is self.windowHandle() and obj.isExposed():
            self._first_frame_seen = True
            QTimer.singleShot(0, self._after_first_frame)
        # Status bar: keep the Logs toggle pinned to its right end.
        if obj is getattr(self, "status_lbl", None) and event.type() in (
                QEvent.Type.Resize, QEvent.Type.Show):
            b = self._logs_btn
            b.adjustSize()
            b.move(obj.width() - b.width() - 10, (obj.height() - b.height()) // 2)
            return False
        # Only handle mouse events on QWidgets that belong to this window
        if not isinstance(obj, QWidget):
            return super().eventFilter(obj, event)
        if not isinstance(event, QMouseEvent):
            return super().eventFilter(obj, event)
        if obj is not self and not self.isAncestorOf(obj):
            return super().eventFilter(obj, event)
        if self.isMaximized():
            return super().eventFilter(obj, event)

        et = event.type()
        if et == QEvent.Type.MouseMove:
            global_pos = event.globalPosition().toPoint()
            local = self.mapFromGlobal(global_pos)
            d = self._edge_at(local)
            if not event.buttons():
                self._set_resize_cursor(d)
        elif et == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
            global_pos = event.globalPosition().toPoint()
            local = self.mapFromGlobal(global_pos)
            d = self._edge_at(local)
            if d:
                # Don't trigger resize on interactive widgets that need the click
                if isinstance(obj, (QPushButton, QLineEdit, QComboBox, NAGOCheckBox)):
                    return super().eventFilter(obj, event)
                edge = self._dir_to_edge(d)
                handle = self.windowHandle()
                if handle is not None:
                    handle.startSystemResize(edge)
                    event.accept()
                    return True
        return super().eventFilter(obj, event)

    def _edge_at(self, pos) -> str:
        m = self._resize_margin
        w, h = self.width(), self.height()
        x, y = pos.x(), pos.y()
        # Only consider edge if the position is inside the window
        if x < 0 or y < 0 or x > w or y > h:
            return ""
        left   = x <= m
        right  = x >= w - m
        top    = y <= m
        bottom = y >= h - m
        if top and left:    return "tl"
        if top and right:   return "tr"
        if bottom and left: return "bl"
        if bottom and right:return "br"
        if left:            return "l"
        if right:           return "r"
        if top:             return "t"
        if bottom:          return "b"
        return ""

    def _dir_to_edge(self, d: str):
        E = Qt.Edge
        m = {
            "l":  E.LeftEdge,
            "r":  E.RightEdge,
            "t":  E.TopEdge,
            "b":  E.BottomEdge,
            "tl": E.TopEdge    | E.LeftEdge,
            "tr": E.TopEdge    | E.RightEdge,
            "bl": E.BottomEdge | E.LeftEdge,
            "br": E.BottomEdge | E.RightEdge,
        }
        return m.get(d, E.RightEdge)

    def _set_resize_cursor(self, d: str):
        cursors = {
            "l":  Qt.CursorShape.SizeHorCursor,  "r":  Qt.CursorShape.SizeHorCursor,
            "t":  Qt.CursorShape.SizeVerCursor,  "b":  Qt.CursorShape.SizeVerCursor,
            "tl": Qt.CursorShape.SizeFDiagCursor,"br": Qt.CursorShape.SizeFDiagCursor,
            "tr": Qt.CursorShape.SizeBDiagCursor,"bl": Qt.CursorShape.SizeBDiagCursor,
        }
        if d:
            self.setCursor(QCursor(cursors[d]))
        else:
            self.unsetCursor()
