"""GameDialog, the Add/Edit game window."""

import datetime
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from PyQt6.QtCore import pyqtSignal, QSize, Qt, QTimer
from PyQt6.QtGui import (
    QColor, QCursor, QFont, QFontMetrics, QIcon, QIntValidator, QPainter, QPalette,
)
from PyQt6.QtWidgets import (
    QApplication, QComboBox, QDialog, QFileDialog, QFrame, QGridLayout, QHBoxLayout,
    QLabel, QLayout, QLineEdit, QListWidget, QListWidgetItem, QMessageBox,
    QPushButton, QRadioButton, QScrollArea, QSizePolicy, QStackedWidget, QTextEdit,
    QVBoxLayout, QWidget,
)

from .common import (
    _fmt_stamp, _fmt_stamp_short, _human_size, _pil_image, _util, _utils, ART_PATH,
    LUDUSAVI_AUTO_BACKUPS, LUDUSAVI_BIN, LUDUSAVI_MANUAL_BACKUPS,
    NAGO_MANUAL_BACKUPS, PREFIXES_PATH, UTIL_NOUN, UTIL_NOUN_PLURAL,
)
from .logs import _NAGOLog, _prefix_run_bridge, _winetricks_bridge
from .db import (
    _save_icon_bytes, db_con, db_get_categories, db_get_game_categories,
    format_playtime, load_config, merge_save_config,
)
from .gog import (
    _parse_upscale_crop, proton_supports_winetricks, SYSTEM_WINE_SENTINEL,
    UMU_DEFAULT_SENTINEL,
)
from .theme import _current_theme, _t, _tint
from .icons import _ButtonSpinner, ph_icon, store_icon, WINDOWS_EXE_EXTS
from .widgets_base import _HairLine, _NAGODialog, NAGOCheckBox, NAGOMessageBox
from .prefix import (
    _norm_prefix_path, _path_within, _tidy_folder_title,
    _trash_or_delete_path, add_dll_overrides, apply_user_env, clean_game_name,
    derive_prefix_path, find_proxy_dlls, find_umu_run, game_bin_folders,
    get_prefixes_root, host_locale_available, is_wine_prefix,
    mangohud_add_no_display, mangohud_fps_cycle, mangohud_uncapped_config,
    merge_mangohud_fps_limit, nago_fps_cycle, name_from_path, parse_dll_overrides,
    PREFIX_ID_SEP, prepare_prefix_for_run, resolve_prefix, slugify,
)
from .display import _gamescope_resolution
from .threads import _NAGOThread
from .tools import (
    _game_shader_cache_dir, _HDRScanWorker, _per_game_shader_cache_on,
    build_umu_env, find_ludusavi, find_winetricks,
)
from .saves import (
    _detect_renpy, _find_install_dir, _find_renpy_save_dir_candidates,
    resolve_steam_prefix,
)
from .upscalers import _upscaler_scan_cached, _UpscalerScanBridge, OPTISCALER_DLL_NAMES
from .optiscaler import (
    ASI_LOADER_NAMES, asi_loader_file, get_optiscaler_version, make_opti_setting,
    optipatcher_file, optiscaler_game_ini, optiscaler_plan, optiscaler_reset_ini,
    parse_opti_setting,
)
from .saves_ui import (
    _ludusavi_sanitize_title, _renpy_store_save_dir, _SAVE_LIST_CACHE,
    _SaveListDelegate, _WholeRowsBox, LudusaviBackupsListWorker,
    LudusaviBackupWorker, LudusaviFindWorker, LudusaviRestorePreviewWorker,
    LudusaviRestoreWorker, ManualBackupWorker, ManualPathsDialog,
    ManualRestoreWorker, RestoreVersionPickerDialog, SaveListView, SaveListWorker,
)
from .proton import (
    _COMBO_DETAIL_ROLE, _COMBO_SEP, _resolve_game_folder, find_system_wine,
    resolve_proton_value,
)
from .processes import (
    _DX_APIS, _DX_RULES, _nago_entries_running_in_prefix, _prefix_run_env,
    _prefix_run_exit_status, _prefix_run_log_footer, _prefix_run_log_header,
    _resolve_prefix_run_runner,
)
from .wine_reg import (
    _apply_tool_dpi_direct, _dpi_claim, _installer_dpi, _restore_tool_dpi,
)
from .run_in_prefix import _RunInPrefixWorker
from .stores import (
    _classify_exe, _is_heroic_installed, _is_lutris_installed,
    _is_minigalaxy_installed, _is_steam_installed, detect_nwjs_engine,
    find_all_gog_games, find_gog_games_heroic, find_gog_games_lutris,
    find_gog_games_minigalaxy, find_steam_games, nwjs_runtime_ok,
    scan_install_dir_for_store, steam_appid_from_exe_path,
)
from .removal import _LEGACY_DX_ENV, _LEGACY_DX_TIP
from .art_workers import SGDBWorker
from .cards import StarRating
from .combos import _AdaptiveStack, NAGOComboBox, ProtonComboBox
from .install_detect import (
    _DETACHED_COVER_WORKERS, _format_last_played, _install_exe_rank,
    _InstalledExePicker, compute_install_result,
)
from .widgets import (
    _HeroBanner, _ImportListDelegate, _SegTab, _tight_btn, _v2_segbar,
    CategoryPillStrip, NAGOChoiceBar,
)


class GameDialog(_NAGODialog):
    # Shader cache size measured off the UI thread (bytes, -1 = none).
    _sc_size_ready = pyqtSignal(int)

    def __init__(self, config: dict, game: dict = None, parent=None,
                 as_tool: bool = False):
        super().__init__(parent)
        self.config = config
        self.game   = game or {}
        # Tool mode is Add-only, decided by WHERE the dialog was opened from
        # (Tools page active → topbar button says "Add Tool" → as_tool=True).
        # Location-based classification replaced the "Add as Tool" checkbox:
        # no state to gate, nothing to mis-tick. Edit never uses this — it
        # preserves the entry's stored is_tool. Tools are Proton-only, so
        # tool mode locks the runner (pills hidden, cur forced to proton).
        self._as_tool = bool(as_tool) and not game
        # Single noun for every user-facing string in this dialog — covers
        # Add-flow tool mode AND editing an existing tool. Wording sweep:
        # tools kept reading "game" in titles, placeholders, prompts.
        self._entity = "tool" if (self._as_tool or bool(self.game.get("is_tool"))) else "game"
        # What the user reads for that entity — "game", or UTIL_NOUN for tools.
        self._noun = _util if self._entity == "tool" else "game"
        if self._as_tool:
            self.setWindowTitle(f"Add {UTIL_NOUN}")
        elif not game:
            self.setWindowTitle("Add Game")
        else:
            self.setWindowTitle(f"Edit {UTIL_NOUN}" if self._entity == "tool" else "Edit Game")
        self.setMinimumWidth(620 + self._SHADOW * 2)
        self.setMaximumWidth(620 + self._SHADOW * 2)
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._pending_cover_path = ""
        self._tmp_prefix_path: "Path | None" = None   # prefix created before game is saved
        self._browse_exe_stash: str = ""   # exe path stashed when switching to Install mode
        self._run_in_prefix_worker = None   # set while an installer/exe is running in the prefix
        self._runner_btns = []
        self._dw = None
        # Tracks whether gog_combo.currentIndexChanged is wired to _on_gog_game_picked.
        # PyQt6's connect() does NOT raise on a duplicate, so we can't rely on
        # try/except to stay single-connected — we track state explicitly instead.
        self._gog_picked_connected = False
        # The last name NAGO itself filled in. A Browse/scan may replace the
        # name only while it's empty or still this value — never one you typed.
        self._name_auto = ""
        self._build()
        # Initial evaluation — Edit opens with fields already populated, so the
        # pill must reflect a converted entry without waiting for an edit.
        self._refresh_nwjs_pill()
        self._cap_size_to_screen()
        self._centered_once = False


    def _cap_size_to_screen(self):
        """Set a maximum height that fits within the screen's available area."""
        screen = self._target_screen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        margin = 24
        max_h = max(self.minimumHeight() or 200, avail.height() - margin * 2)
        self.setMaximumHeight(max_h)
        # Width is fixed at 620 — no max_w override needed

    def _target_screen(self):
        screen = None
        if self.parent() is not None and self.parent().window() is not None:
            screen = self.parent().window().screen()
        if screen is None:
            screen = QApplication.screenAt(QCursor.pos()) or QApplication.primaryScreen()
        return screen

    def showEvent(self, event):
        super().showEvent(event)
        if not self._centered_once:
            self._centered_once = True
            self._cap_size_to_screen()
            QTimer.singleShot(0, self._fit_v2_height)

    def _fit_v2_height(self):
        """Grow the dialog until no section needs its scrollbar. The fixed
        820 px fits with NAGO's test fonts, but a bigger system font or
        scaling makes the pages taller; measuring beats guessing a number.
        Only ever grows (a dialog shrinking under the mouse jumps), and never
        past the screen — there the scrollbar is the fallback."""
        pages = getattr(self, "_v2_pages", None)
        if not pages or not self.isVisible():
            return
        over = 0
        for sa in pages.values():
            pg, vp = sa.widget(), sa.viewport()
            if pg is None or vp.width() <= 0:
                continue
            lay = pg.layout()
            need = lay.heightForWidth(vp.width()) if (lay and lay.hasHeightForWidth()) else -1
            if need < 0:
                need = pg.sizeHint().height()
            over = max(over, need - vp.height(),
                       sa.verticalScrollBar().maximum() if sa.isVisible() else 0)
        if over <= 0:
            return
        h = self.height() + over
        screen = self._target_screen()
        if screen is not None:
            avail = screen.availableGeometry()
            h = min(h, avail.height() - 48)
            if h <= self.height():
                return
            self.setMaximumHeight(max(self.maximumHeight(), h))
            self.setFixedHeight(h)
            # Keep the footer on screen: shift up by what went past the bottom.
            g = self.frameGeometry()
            if g.bottom() > avail.bottom() - 24:
                self.move(g.x(), max(avail.top() + 24, g.y() - (g.bottom() - avail.bottom() + 24)))
        else:
            self.setFixedHeight(h)

    def _lock_height(self):
        # One height for every entry kind (Add included): the sections take
        # turns in the one pane, so the tallest section decides — not the
        # runner. 784 fit every section until Display gained its rows: with
        # the OptiScaler name warning (two lines) and the "Game supports" scan
        # line both showing, it needed a scrollbar. +36 = room for each of
        # those two lines to wrap one 18 px line further than measured.
        EDIT_H = 820
        h = EDIT_H

        # setFixedHeight pins min == max, which silently overrides
        # _cap_size_to_screen's setMaximumHeight. Clamp against the screen here
        # so a tall dialog can never push the Save/Cancel footer off a short
        # display: content squashing is recoverable, an unreachable footer is
        # not. Margin matches _cap_size_to_screen (24 * 2).
        screen = self._target_screen()
        if screen is not None:
            _avail_h = screen.availableGeometry().height() - 48
            if _avail_h > 400:
                h = min(h, _avail_h)

        self.setFixedHeight(h)

    def _build(self):
        # Outer transparent layout — QDialog itself is transparent so rounded corners work
        outer = QVBoxLayout(self)
        outer.setContentsMargins(self._SHADOW, self._SHADOW, self._SHADOW, self._SHADOW)
        outer.setSpacing(0)
        root = QFrame()
        root.setObjectName("dialogRoot")
        outer.addWidget(root)

        # Banner flush with the dialog edge; each layout insets its own body
        # and the footer.
        layout = QVBoxLayout(root)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # ── Parking holder ────────────────────────────────────────────────
        # Every control below is built once and then taken into the Add or
        # Edit layout that uses it. Controls a given dialog doesn't show stay
        # here: a hidden parent, so their values still save and a show() from
        # a type-change handler can't turn them into stray top-level windows.
        self._park = QWidget(root)
        self._park.hide()
        self._park_lay = QVBoxLayout(self._park)

        # Default to Proton for the Add flow; keep the stored value when editing
        cur = self.game.get("game_type") or ("proton" if not self.game else "native")
        if self._as_tool:
            cur = "proton"  # tools are Proton-only; runner pills hidden below

        # ── Runner picker state (Add flow) / runner badge (Edit flow) ─────
        # The Add layout's nav drives these pills (clicking one runs exactly
        # the handler below); the Edit layout shows the badge row.
        if not self.game:
            # Detect available import sources once — used by both the Import
            # runner button's enabled state and the sub-picker below.
            _steam_ok      = _is_steam_installed()
            _heroic_ok     = _is_heroic_installed()
            _lutris_ok     = _is_lutris_installed()
            _minigalaxy_ok = _is_minigalaxy_installed()
            _any_import_ok = _steam_ok or _heroic_ok or _lutris_ok or _minigalaxy_ok

            self._runner_btns = []

            def _make_runner_handler(_val):
                """Return the toggled handler for a runner pill button."""
                def _handler(checked):
                    if not checked:
                        return
                    # One runner at a time: the checked pill wins.
                    for _b in self._runner_btns:
                        _b.setChecked(_b.property("runnerValue") == _val)
                    # Sync type_combo for native/proton — import waits for
                    # sub-picker selection before setting a game type.
                    _idx = {"native": 0, "proton": 1}.get(_val)
                    if _idx is not None:
                        self.type_combo.setCurrentIndex(_idx)
                    # Row 1: switch top-row (toggle / picker / empty)
                    _r1 = {"native": 0, "proton": 1, "import": 2}
                    self._add_runner_page = _r1.get(_val, 0)
                    # Row 2: exe row for Native/Proton; Import handled by _on_import_source_picked
                    if hasattr(self, "_row2_stack") and _val in ("native", "proton"):
                        self._row2_stack.setCurrentIndex(0)
                    if _val == "import":
                        # Auto-select the first *enabled* source. The button list
                        # now includes disabled (undetected) sources, so [0] could
                        # be one that isn't installed. If none are enabled, pick
                        # nothing — same as the old empty-row behaviour.
                        _first_enabled = next(
                            (b for b in self._import_src_btns if b.isEnabled()),
                            None,
                        )
                        if _first_enabled is not None:
                            self._on_import_source_picked(
                                _first_enabled.text().strip().lower()
                            )
                    else:
                        for _isb in self._import_src_btns:
                            _isb.setChecked(False)
                        self._gog_import_source = None
                    # Reset Proton install mode to Browse whenever leaving Proton
                    # so returning to Proton (e.g. via auto-switch) always starts
                    # in Browse mode, not a stale Install state.
                    if _val != "proton":
                        self._proton_install_mode = "browse"
                return _handler

            for _rl, _rv in (("Native", "native"), ("Proton", "proton"), ("Import", "import")):
                _btn = QPushButton(_rl)
                _btn.setCheckable(True)
                _btn.setChecked(_rv == cur)
                _btn.setProperty("runnerValue", _rv)
                if _rv == "import" and not _any_import_ok:
                    # No importable launcher present — the Add nav greys its
                    # Import item and shows this tooltip.
                    _btn.setEnabled(False)
                    _btn.setToolTip(
                        "No supported launcher detected — install Steam, Heroic, "
                        "or Lutris to import games from it."
                    )
                # toggled: fires on both programmatic and user changes — used
                # to keep the pills in sync when auto-switching runner from
                # _browse_exe (setChecked calls).
                _btn.toggled.connect(_make_runner_handler(_rv))
                # clicked: only genuine user interaction — clears the stale
                # Browse field when the user manually switches runner.
                _btn.clicked.connect(self._clear_exe_browse_field)
                # Runner is one of the pill's three conditions — re-evaluate on
                # any manual switch so it can't linger after leaving Native.
                _btn.toggled.connect(lambda _c: self._refresh_nwjs_pill())
                self._park_lay.addWidget(_btn)
                self._runner_btns.append(_btn)

            # ── Import sources: Steam / Heroic / Lutris / Minigalaxy ──────
            # Every source gets a button; undetected launchers are disabled.
            # The Add layout shows the detected ones as a choice bar (with
            # these icons) and clicks these buttons.
            self._import_src_btns = []
            # SVG filenames for each import source — matches files in icons/
            _IMPORT_SOURCES = (
                ("Steam",  "steam",  "steam",               _steam_ok),
                ("Heroic", "heroic", "heroicgameslauncher",  _heroic_ok),
                ("Lutris", "lutris", "lutris",               _lutris_ok),
                ("Minigalaxy", "minigalaxy", "gogdotcom",    _minigalaxy_ok),
            )
            _si_color = "#18181b" if _current_theme() == "light" else _tint("#ffffff")
            for _il, _iv, _svg_name, _idetected in _IMPORT_SOURCES:
                _ibtn = QPushButton(f"  {_il}")
                _ibtn.setIcon(store_icon(_svg_name, 18, _si_color))
                _ibtn.setCheckable(True)
                _ibtn.setEnabled(_idetected)
                _ibtn.clicked.connect(
                    lambda _=False, v=_iv: self._on_import_source_picked(v)
                )
                self._park_lay.addWidget(_ibtn)
                self._import_src_btns.append(_ibtn)
        if self.game:
            _gt = self.game.get("game_type", "native")
            _umu_store = (self.game.get("umu_store") or "none").lower()

            # (label, dark-bg, fg-text)
            # bg = very dark tint of brand color; fg = brand accent color
            _is_lt3 = _current_theme() == "light"
            def _sc(dark_bg, light_bg, dark_fg, light_fg):
                return (light_bg if _is_lt3 else dark_bg, light_fg if _is_lt3 else dark_fg)
            _STORE_COLORS = {
                "gog":         ("GOG",        *_sc("#1e0d4a", "#f3e8ff", "#c084fc", "#7e22ce")),
                "egs":         ("Epic",        *_sc("#002d4a", "#e0f9ff", "#38d0ff", "#0e7490")),
                "steam":       ("Steam",       *_sc("#0d2540", "#e0f2fe", "#7dd3fc", "#0369a1")),
                "amazon":      ("Amazon",      *_sc("#3a2200", "#fff7ed", "#ffaa22", "#c2410c")),
                "battlenet":   ("Battle.net",  *_sc("#002244", "#eff6ff", "#22b8ff", "#1d4ed8")),
                "ea":          ("EA",          *_sc("#3a1800", "#fff7ed", "#fb8c4a", "#c2410c")),
                "humble":      ("Humble",      *_sc("#3a1200", "#fff7ed", "#e8804d", "#9a3412")),
                "itchio":      ("itch.io",     *_sc("#3a0d0d", "#fff1f2", "#ff7070", "#be123c")),
                "ubisoft":     ("Ubisoft",     *_sc("#001a38", "#eff6ff", "#2288f0", "#1d4ed8")),
                "zoomplatform":("Zoom",        *_sc("#001a38", "#eff6ff", "#60aeff", "#1d4ed8")),
            }
            _is_lt2 = _current_theme() == "light"
            _runner_labels = {
                "native": ("Native", "#dcfce7" if _is_lt2 else "#0d3320", "#166534" if _is_lt2 else "#6ee7b7"),
                "proton": ("Proton", "#fef3c7" if _is_lt2 else "#2a1f00", "#92400e" if _is_lt2 else "#fbbf24"),
                "steam":  ("Steam",  "#e0f2fe" if _is_lt2 else "#0d2540", "#0369a1" if _is_lt2 else "#7dd3fc"),
            }

            # For Proton games, show the store badge if a known store is set
            if _gt == "proton" and _umu_store in _STORE_COLORS:
                _runner_label, _runner_bg, _runner_fg = _STORE_COLORS[_umu_store]
            elif _gt == "gog":
                _runner_label, _runner_bg, _runner_fg = _STORE_COLORS["gog"]
            elif _gt == "steam":
                _runner_label, _runner_bg, _runner_fg = _runner_labels["steam"]
            else:
                _runner_label, _runner_bg, _runner_fg = _runner_labels.get(
                    _gt, ("Unknown", _t("#2d2d32", "#e4e4e8"), _t("#a1a1aa", "#71717a")))

            # NW.js does NOT replace the runner badge — it is a SECOND badge
            # beside it. Both are true at once and mean different things: the
            # runner badge is what the entry IS (a Proton game, with its prefix,
            # Proton page and Proton right-click actions), the NW.js badge is
            # what will actually execute it. Teal, not NW.js's own green:
            # Native is already green and the point is telling the two apart.
            #
            # Shown on flag + usable runtime, matching the launch path exactly:
            # a ticked flag with no runtime runs under Proton, and no NW.js
            # badge appears for it.
            _show_nwjs_badge = False
            try:
                _show_nwjs_badge = bool(
                    self.game.get("use_nwjs")
                    and nwjs_runtime_ok((load_config().get("nwjs_path", "") or "").strip()))
            except Exception:
                _show_nwjs_badge = False

            runner_badge = QLabel(_runner_label)
            runner_badge.setStyleSheet(
                f"color: {_runner_fg}; background: {_runner_bg};"
                f"border-radius: 5px; padding: 2px 9px;"
                f"font-size: 11px; font-weight: 700;"
            )
            runner_badge.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

        _initial_title = self.game.get("name", "") if self.game else ""

        # NW.js informational pill (Add flow; the Edit flow shows the badge
        # instead). Informational only: it reports that the entry is wired to
        # run through NW.js, and changes nothing about how it launches.
        # Derived live from the exe/args fields rather than stored in a
        # column — see _refresh_nwjs_pill for why.
        self._nwjs_pill = QLabel("NW.js")
        # Same geometry and weight as runner_badge — the Add-flow counterpart
        # of that badge. runner_badge only exists in the Edit flow, so the
        # styling is repeated here rather than shared.
        _nw_lt = _current_theme() == "light"
        self._nwjs_pill.setStyleSheet(
            f"color: {'#0f766e' if _nw_lt else '#5eead4'};"
            f"background: {'#ccfbf1' if _nw_lt else '#0d2f33'};"
            f"border-radius: 5px; padding: 2px 9px;"
            f"font-size: 11px; font-weight: 700;"
        )
        self._nwjs_pill.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._nwjs_pill.setVisible(False)
        self._park_lay.addWidget(self._nwjs_pill)

        # Name input — borderless, bold; each layout restyles it for its banner.
        class _CenteredPlaceholderTextEdit(QTextEdit):
            """QTextEdit's native placeholderText always renders left-aligned,
            ignoring the document's centered defaultTextOption — confirmed by
            direct render test, not assumed. Paint it manually instead so an
            empty Add-flow field ("New Game") centers the same way a typed
            name does. setPlaceholderText is overridden (not the real Qt one)
            so existing call sites don't need to change."""
            def __init__(self, *_a, **_kw):
                super().__init__(*_a, **_kw)
                self._ph_text = ""

            def setPlaceholderText(self, text):
                self._ph_text = text

            def paintEvent(self, event):
                super().paintEvent(event)
                if self.document().isEmpty() and self._ph_text:
                    _p = QPainter(self.viewport())
                    _p.setFont(self.font())
                    # Read the palette's PlaceholderText role so this field
                    # always matches every native placeholder — the faded
                    # color is defined once in _apply_palette, both themes.
                    _p.setPen(self.palette().color(
                        QPalette.ColorRole.PlaceholderText))
                    _p.drawText(self.viewport().rect(),
                                getattr(self, "_ph_align", Qt.AlignmentFlag.AlignHCenter)
                                | Qt.AlignmentFlag.AlignTop,
                                self._ph_text)
                    _p.end()

        self.name_input = _CenteredPlaceholderTextEdit(_initial_title)
        self.name_input.setObjectName("dlgNameInput")
        self.name_input.setPlaceholderText(f"New {UTIL_NOUN}" if self._entity == "tool" else "New Game")
        self.name_input.setAcceptRichText(False)
        # Names that wrap past two visual lines used to be clipped with no way to
        # reach the hidden text (height is fixed at two lines, scrollbars off).
        # Allow the vertical scrollbar to appear on demand so nothing is ever lost;
        # short one/two-line names — the common case — still show no scrollbar.
        self.name_input.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.name_input.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.name_input.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        self.name_input.document().setDocumentMargin(0)
        self.name_input.setContentsMargins(0, 0, 0, 0)
        # Center-align the document text
        def _apply_center_align():
            _opt = self.name_input.document().defaultTextOption()
            # The Edit banner left-aligns the name (see _build_edit_v2).
            _opt.setAlignment(getattr(self, "_name_align", Qt.AlignmentFlag.AlignHCenter))
            self.name_input.document().setDefaultTextOption(_opt)
        _apply_center_align()
        self._apply_name_align = _apply_center_align
        # One line of text, always: Enter or a pasted line break becomes a
        # space. The two-line height is visual wrapping only — a real line
        # break used to be saved into the name (it allowed up to two blocks).
        def _enforce_two_lines():
            _doc = self.name_input.document()
            if _doc.blockCount() > 1:
                _txt = re.sub(r"\s*[\r\n\u2028\u2029]+\s*", " ",
                              self.name_input.toPlainText())
                self.name_input.blockSignals(True)
                self.name_input.setPlainText(_txt)
                self.name_input.blockSignals(False)
                _cursor = self.name_input.textCursor()
                _cursor.movePosition(_cursor.MoveOperation.End)
                self.name_input.setTextCursor(_cursor)
            _apply_center_align()
        self.name_input.document().contentsChanged.connect(_enforce_two_lines)
        # Fix height to 2 lines — set font explicitly so metrics match QSS 20px
        _name_font = self.name_input.font()
        _name_font.setPixelSize(22)
        _name_font.setBold(True)
        self.name_input.setFont(_name_font)
        _fm = self.name_input.fontMetrics()
        _line_h = _fm.lineSpacing()
        self.name_input.setFixedHeight(_line_h * 2 + 16)
        self._park_lay.addWidget(self.name_input)
        if self.game:
            # Runner badge + NW.js badge, side by side: "a Proton game,
            # currently executed by NW.js". Built UNCONDITIONALLY, then shown
            # or hidden, so toggling the checkbox in an open Edit dialog
            # updates it without a save-and-reopen.
            _badge_box = QWidget()
            _badge_box.setObjectName("transparentBg")
            _bb = QHBoxLayout(_badge_box)
            _bb.setContentsMargins(0, 0, 0, 0)
            _bb.setSpacing(5)
            _bb.addWidget(runner_badge)
            _nw_badge = QLabel("NW.js")
            self._nwjs_edit_badge = _nw_badge
            _nw_badge.setStyleSheet(
                f"color: {'#0f766e' if _is_lt2 else '#5eead4'};"
                f"background: {'#ccfbf1' if _is_lt2 else '#0d2f33'};"
                f"border-radius: 5px; padding: 2px 9px;"
                f"font-size: 11px; font-weight: 700;"
            )
            _nw_badge.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            _nw_badge.setToolTip(
                "Running through the NW.js runtime instead of Proton.\n"
                "The Proton settings still apply as the fallback: if the\n"
                "runtime is missing or the checkbox is cleared, this game\n"
                "launches under Proton with its prefix as normal.\n"
                "\n"
                "Toggle: Game ▸ NW.js runtime.")
            _bb.addWidget(_nw_badge)
            _nw_badge.setVisible(_show_nwjs_badge)
            # Same height as the category badges they share the banner with
            # (catBadge is fixed at 24), so the row reads as one strip.
            for _b in (runner_badge, _nw_badge):
                _b.setFixedHeight(24)
                _b.setAlignment(Qt.AlignmentFlag.AlignCenter)
            # Fixed: the runner badges never give up width to categories
            # (a crowded row used to squeeze "Proton" into "roton").
            _badge_box.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            self._runner_badge_box = _badge_box
            self._park_lay.addWidget(_badge_box)

        # ── Playtime stats (Edit banner) ────────────────────────────────────
        def _stat_widget(label: str, value: str) -> QWidget:
            w = QFrame()
            w.setObjectName("statWidget")
            w.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
            w.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Minimum)
            wv = QVBoxLayout(w)
            wv.setContentsMargins(8, 6, 8, 6)
            wv.setSpacing(2)
            lbl = QLabel(label.upper())
            lbl.setObjectName("statLabel")
            val = QLabel(value if value else "—")
            val.setObjectName("statValue")
            wv.addWidget(lbl)
            wv.addWidget(val)
            w._val_lbl = val   # exposed so callers can live-update the value
            return w

        # Always read playtime stats fresh from DB so the dialog shows accurate
        # values even if the in-memory game dict is stale (e.g. opened right
        # after a session ended, or re-opened without a full library reload).
        _gid = self.game.get("id") if self.game else None
        if _gid:
            _scon = None
            try:
                _scon = db_con()
                _srow = _scon.execute(
                    "SELECT playtime_minutes, last_session_minutes, last_played "
                    "FROM games WHERE id=?", (_gid,)
                ).fetchone()
                if _srow:
                    _pt_minutes = int(_srow[0] or 0)
                    _ls_minutes = int(_srow[1] or 0)
                    _lp_raw     = _srow[2] or ""
                else:
                    _pt_minutes, _ls_minutes, _lp_raw = 0, 0, ""
            except Exception:
                _pt_minutes = self.game.get("playtime_minutes", 0)
                _ls_minutes = self.game.get("last_session_minutes", 0)
                _lp_raw     = self.game.get("last_played", "")
            finally:
                if _scon is not None:
                    _scon.close()
        else:
            _pt_minutes = self.game.get("playtime_minutes", 0) if self.game else 0
            _ls_minutes = self.game.get("last_session_minutes", 0) if self.game else 0
            _lp_raw     = self.game.get("last_played", "") if self.game else ""
        _pt_text = format_playtime(_pt_minutes) or "—"
        _ls_text = format_playtime(_ls_minutes) if _ls_minutes else "—"
        _lp_text = _format_last_played(_lp_raw)

        stats_row = QWidget()
        self._stats_row = stats_row
        stats_h = QHBoxLayout(stats_row)
        stats_h.setContentsMargins(0, 0, 0, 0)
        stats_h.setSpacing(6)
        # Playtime is manually editable via right-click (edit mode only).
        # The edited value is STAGED here and written to the DB only on
        # Save Changes; closing the dialog any other way discards it.
        self._pt_stat_widget = _stat_widget("Playtime", _pt_text)
        self._pt_minutes_staged = int(_pt_minutes or 0)
        self._playtime_dirty = False
        if self.game and self.game.get("id"):
            self._pt_stat_widget.setToolTip("Right-click to edit playtime")
            self._pt_stat_widget.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            self._pt_stat_widget.customContextMenuRequested.connect(self._edit_playtime_popup)
        stats_h.addWidget(self._pt_stat_widget)
        stats_h.addWidget(_stat_widget("Last session", _ls_text))
        _lp_widget = _stat_widget("Last played", _lp_text)
        _lp_exact = _format_last_played(_lp_raw, exact=True)
        if _lp_exact:
            _lp_widget.setToolTip(_lp_exact)
        stats_h.addWidget(_lp_widget)
        self._park_lay.addWidget(stats_row)

        # ── Type combo — the entry kind; never shown ───────────────────────
        # The save path and every type-change handler read it. Edit fixes it
        # at open; in Add the runner pills and Import sources set it.
        self.type_combo = NAGOComboBox()
        self.type_combo.setObjectName("dlgCombo")
        for label, value in [("Native", "native"), ("Proton", "proton"),
                              ("GOG", "gog"), ("Steam", "steam")]:
            self.type_combo.addItem(label, userData=value)
        idx_for_type = {"native": 0, "proton": 1, "gog": 2, "steam": 3}.get(cur, 0)
        self.type_combo.setCurrentIndex(idx_for_type)
        self.type_combo.setVisible(False)  # state only — never shown
        self._park_lay.addWidget(self.type_combo)

        # ── Executable / source controls ──────────────────────────────────
        # QStackedWidgets whose pages map to runner states.
        #
        # Add flow — the row-2 stack, which the Add layout shows as is:
        #   Native + Proton:  exe path input  +  Browse button
        #   Import → Steam:   steam combo     +  Rescan button
        #   Import → GOG:     gog combo       +  Rescan button
        #   plus installer options (Proton + Run installer only).
        #
        # Edit flow — _src_stack:
        #   page 0 (Native/Proton):  exe input + Browse
        #   page 1 (Steam):          steam combo + Rescan
        #   page 2 (GOG):            gog inner stack (import/browse)

        if not self.game:
            # Which runner the Add flow is on: 0 Native, 1 Proton, 2 Import.
            # _exe_browse_is_install_mode reads it; the runner pills and
            # _on_type_change write it.
            self._add_runner_page = 0
            self._proton_install_mode = "browse"

            # ── Row 2: input / combo stack (with hint label per page) ────
            # Each page contains its input row + its own hint label so the
            # hint is always adjacent to its field. No separate hint row in
            # sv means _inst_options_row appears directly below with no gap.
            self._row2_stack = _AdaptiveStack()
            self._row2_stack.setSizePolicy(
                QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
            )
            self._row2_stack.currentChanged.connect(
                lambda _: self._row2_stack.updateGeometry()
            )

            # Page 0 — exe input + Browse + hint (Native + Proton)
            _r2_exe = QWidget()
            _r2_exe_v = QVBoxLayout(_r2_exe)
            _r2_exe_v.setContentsMargins(0, 0, 0, 0)
            _r2_exe_v.setSpacing(4)
            _r2_exe_row = QHBoxLayout()
            _r2_exe_row.setContentsMargins(0, 0, 0, 0)
            _r2_exe_row.setSpacing(8)
            self.exe_input = QLineEdit("")
            self.exe_input.setObjectName("dlgInput")
            self.exe_input.setPlaceholderText(f"Path to {self._noun} executable")
            self._exe_browse_btn = QPushButton("Browse…")
            self._exe_browse_btn.setObjectName("secondary")
            _tight_btn(self._exe_browse_btn, 32)
            self._exe_browse_btn.clicked.connect(self._on_exe_browse_btn_clicked)
            # Label + field + the Browse/Run-installer button underneath, so
            # the path gets the full width (same pattern as Edit).
            _r2_exe_v.setSpacing(8)
            _exe_lbl = QLabel(f"{self._noun.capitalize()} executable")
            _exe_lbl.setObjectName("fieldHintSm")
            _r2_exe_v.addWidget(_exe_lbl)
            _r2_exe_v.addWidget(self.exe_input)
            _r2_exe_row.addWidget(self._exe_browse_btn)
            _r2_exe_row.addStretch(1)
            _r2_exe_v.addLayout(_r2_exe_row)
            self.exe_hint = QLabel("")
            self.exe_hint.setObjectName("fieldHint")
            self.exe_hint.setVisible(False)
            _r2_install_widget = QWidget()
            _r2_install_v = QVBoxLayout(_r2_install_widget)
            _r2_install_v.setContentsMargins(0, 4, 0, 0)
            _r2_install_v.setSpacing(8)
            _r2_install_row = QHBoxLayout()
            _r2_install_row.setContentsMargins(0, 0, 0, 0)
            _r2_install_row.setSpacing(8)
            self._install_dir_input = QLineEdit("")
            self._install_dir_input.setObjectName("dlgInput")
            self._install_dir_input.setPlaceholderText("Fills in from the executable")
            self._install_dir_browse_btn = QPushButton("Browse…")
            self._install_dir_browse_btn.setObjectName("secondary")
            _tight_btn(self._install_dir_browse_btn, 32)
            self._install_dir_browse_btn.clicked.connect(self._browse_install_dir)
            # The label lives INSIDE the widget whose visibility Install mode
            # and tool mode toggle, so it hides with its field.
            _inst_lbl = QLabel("Install folder")
            _inst_lbl.setObjectName("fieldHintSm")
            _r2_install_v.addWidget(_inst_lbl)
            _r2_install_v.addWidget(self._install_dir_input)
            _r2_install_row.addWidget(self._install_dir_browse_btn)
            _r2_install_row.addStretch(1)
            _r2_install_v.addLayout(_r2_install_row)
            _r2_exe_v.addWidget(_r2_install_widget)
            self._install_dir_widget = _r2_install_widget
            # The Add layout slots the found / not-found hint in here.
            self._exe_card_layout = _r2_exe_v
            # Wine Prefix dropdown — tools only, replaces the install-folder
            # row above (nothing reads install_dir for a tool). Visible in
            # BOTH Browse and Install sub-modes, unlike install_dir which
            # only shows in Browse — see _sync_exe_browse_btn_state. Gated
            # on tool mode at the CALL itself (not just visibility) since
            # populating it runs several DB queries — no reason to pay that
            # cost on every plain Add Game, by far the more common flow.
            self._prefix_dropdown_widget = None
            if self._entity == "tool":
                _pfx_box = QWidget()
                _pfx_v = QVBoxLayout(_pfx_box)
                _pfx_v.setContentsMargins(0, 4, 0, 0)
                _pfx_v.setSpacing(6)
                _pfx_lbl = QLabel("Wine prefix")
                _pfx_lbl.setObjectName("fieldHintSm")
                _pfx_v.addWidget(_pfx_lbl)
                _pfx_v.addWidget(self._build_prefix_dropdown_widget())
                _r2_exe_v.addWidget(_pfx_box)
                self._prefix_dropdown_widget = _pfx_box
                self._install_dir_widget.setVisible(False)
            self._row2_stack.addWidget(_r2_exe)   # index 0

            # Page 1 — Steam combo + Rescan + hint
            _r2_steam = QWidget()
            _r2_steam_v = QVBoxLayout(_r2_steam)
            _r2_steam_v.setContentsMargins(0, 0, 0, 0)
            _r2_steam_v.setSpacing(4)
            _r2_steam_row = QHBoxLayout()
            _r2_steam_row.setContentsMargins(0, 0, 0, 0)
            _r2_steam_row.setSpacing(8)
            self.steam_combo = NAGOComboBox()
            self.steam_combo.setObjectName("dlgCombo")
            self.steam_combo.currentIndexChanged.connect(self._on_steam_game_picked)
            _r2_steam_row.addWidget(self.steam_combo, 1)
            self._steam_rescan_btn = QPushButton("↺  Rescan")
            self._steam_rescan_btn.setObjectName("secondary")
            self._steam_rescan_btn.clicked.connect(self._rescan_steam)
            _r2_steam_row.addWidget(self._steam_rescan_btn)
            _r2_steam_v.addLayout(_r2_steam_row)
            self.steam_hint = QLabel("")
            self.steam_hint.setObjectName("fieldHint")
            _r2_steam_v.addWidget(self.steam_hint)
            self._row2_stack.addWidget(_r2_steam)   # index 1

            # Page 2 — GOG combo + Rescan + hint
            _r2_gog = QWidget()
            _r2_gog_v = QVBoxLayout(_r2_gog)
            _r2_gog_v.setContentsMargins(0, 0, 0, 0)
            _r2_gog_v.setSpacing(4)
            _r2_gog_row = QHBoxLayout()
            _r2_gog_row.setContentsMargins(0, 0, 0, 0)
            _r2_gog_row.setSpacing(8)
            self.gog_combo = NAGOComboBox()
            self.gog_combo.setObjectName("dlgCombo")
            _r2_gog_row.addWidget(self.gog_combo, 1)
            _gog_rescan_btn = QPushButton("↺  Rescan")
            _gog_rescan_btn.setObjectName("secondary")
            _gog_rescan_btn.clicked.connect(self._rescan_gog)
            _r2_gog_row.addWidget(_gog_rescan_btn)
            _r2_gog_v.addLayout(_r2_gog_row)
            self.gog_hint = QLabel("")
            self.gog_hint.setObjectName("fieldHint")
            _r2_gog_v.addWidget(self.gog_hint)
            self._row2_stack.addWidget(_r2_gog)   # index 2

            self._park_lay.addWidget(self._row2_stack)

            # ── Row 4: installer options (Proton+Install only) ────────────
            # Built later, in the footer (Add flow, Proton-only). Initialised
            # here because _on_type_change can fire during construction, before
            # the footer exists.

            self._inst_options_row = QWidget()
            _ior = QHBoxLayout(self._inst_options_row)
            _ior.setContentsMargins(0, 4, 0, 4)
            _ior.setSpacing(16)
            self._inst_scale_cb = NAGOCheckBox("Scale")
            self._inst_scale_cb.setChecked(True)
            self._inst_scale_cb.setToolTip(
                "Sets Wine screen DPI to match your display's logical DPI for this\n"
                "installer run only. Restored (key deleted) when the installer exits."
            )
            self._inst_jp_locale_cb = NAGOCheckBox("Japanese locale")
            self._inst_jp_locale_cb.setChecked(False)
            self._inst_jp_locale_cb.setToolTip(
                "Runs the installer with a Japanese locale (LANG=ja_JP.UTF-8,\n"
                "HOST_LC_ALL=ja_JP.UTF-8, LANGUAGE=ja_JP — the same variables a\n"
                "launch uses). Also saved as the game's launch locale."
            )
            self._inst_scale_cb.setSwitch("Matches your DPI", label="Scale to display")
            self._inst_jp_locale_cb.setSwitch("")
            _ior.addWidget(self._inst_scale_cb, 1)
            _ior.addWidget(self._inst_jp_locale_cb, 1)
            # NOTE: "Add as Tool" deliberately does NOT live here. Scale and
            # Japanese locale are true install options (they only affect an
            # installer run); "Add as Tool" is entry classification and applies
            # equally to a portable tool picked in Browse mode. This row is
            # Install-mode-only, so hosting it here made portable tools
            # (portable MO2 etc.) impossible to flag. It's built in the footer
            # row instead, next to the Add Game button.
            self._inst_options_row.setVisible(False)
            self._park_lay.addWidget(self._inst_options_row)

            # ── Stubs for attributes not built in Add flow ────────────────
            # _gog_mode is read by _save for every GOG entry. Add never set it
            # unless a browsed exe happened to be a GOG install, so saving an
            # Import → Heroic/Lutris/Minigalaxy pick died with AttributeError
            # and the Add Game button silently did nothing.
            self._gog_mode          = "import"
            self._gog_import_source = None
            self._gog_browse_name   = ""
            self._gog_stack         = None
            self._gog_import_widget = None
            self._gog_browse_widget = None
            self.gog_exe_input      = QLineEdit()
            self._gog_browse_hint   = QLabel("")
            self._steam_name_lbl    = QLabel()

            self.gog_combo.currentIndexChanged.connect(self._on_gog_game_picked)
            self._gog_picked_connected = True

            # Start on the exe row, with the runner page matching `cur`.
            self._add_runner_page = {"native": 0, "proton": 1, "import": 2}.get(cur, 1)
            self._row2_stack.setCurrentIndex(0)

        else:
            # ── Edit flow ─────────────────────────────────────────────────
            # Simple QStackedWidget — type is fixed at open, never switches.
            self._src_stack = _AdaptiveStack()
            self._src_stack.setSizePolicy(
                QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
            )

            # Page 0 — Native / Proton: exe input + Browse
            _pg_exe = QWidget()
            _pge_v = QVBoxLayout(_pg_exe)
            _pge_v.setContentsMargins(0, 0, 0, 0)
            _pge_v.setSpacing(4)
            _pge_row = QHBoxLayout()
            _pge_row.setContentsMargins(0, 0, 0, 0)
            _pge_row.setSpacing(8)
            self.exe_input = QLineEdit(
                self.game.get("exe_path", "") if cur not in ("steam", "gog") else ""
            )
            self.exe_input.setObjectName("dlgInput")
            self.exe_input.setPlaceholderText(f"Path to {self._noun} executable")
            self._exe_browse_btn = QPushButton("Browse")
            self._exe_browse_btn.setObjectName("secondary")
            self._exe_browse_btn.clicked.connect(self._on_exe_browse_btn_clicked)
            # Browse sits UNDER the field so the path gets the full width.
            _pge_v.setSpacing(8)
            _pge_v.addWidget(self.exe_input)
            self._exe_browse_btn.setText("Browse…")
            _tight_btn(self._exe_browse_btn, 32)
            _pge_row.addWidget(self._exe_browse_btn)
            _pge_row.addStretch(1)
            _pge_v.addLayout(_pge_row)
            self._src_stack.addWidget(_pg_exe)   # index 0

            # Page 1 — Steam: combo + name label + Rescan
            _pg_steam = QWidget()
            _pgs_v = QVBoxLayout(_pg_steam)
            _pgs_v.setContentsMargins(0, 0, 0, 0)
            _pgs_v.setSpacing(4)
            _pgs_row = QHBoxLayout()
            _pgs_row.setContentsMargins(0, 0, 0, 0)
            _pgs_row.setSpacing(8)
            self.steam_combo = NAGOComboBox()
            self.steam_combo.setObjectName("dlgCombo")
            self.steam_combo.currentIndexChanged.connect(self._on_steam_game_picked)
            _pgs_row.addWidget(self.steam_combo, 1)
            self._steam_name_lbl = QLabel()
            self._steam_name_lbl.setObjectName("dlgReadOnly")
            self._steam_name_lbl.setVisible(False)
            _pgs_row.addWidget(self._steam_name_lbl, 1)
            self._steam_rescan_btn = QPushButton("↺  Rescan")
            self._steam_rescan_btn.setObjectName("secondary")
            self._steam_rescan_btn.clicked.connect(self._rescan_steam)
            _pgs_row.addWidget(self._steam_rescan_btn)
            _pgs_v.addLayout(_pgs_row)
            self.steam_hint = QLabel("")
            self.steam_hint.setObjectName("fieldHint")
            _pgs_v.addWidget(self.steam_hint)
            self._src_stack.addWidget(_pg_steam)   # index 1

            # Page 2 — GOG: inner stack (import combo / browse path)
            _pg_gog = QWidget()
            self._gog_mode          = "import"
            self._gog_import_source = None
            self._gog_browse_name   = ""
            _pgg_v = QVBoxLayout(_pg_gog)
            _pgg_v.setContentsMargins(0, 0, 0, 0)
            _pgg_v.setSpacing(4)
            self._gog_stack = QStackedWidget()
            self._gog_import_widget = QWidget()
            _giw_v = QVBoxLayout(self._gog_import_widget)
            _giw_v.setContentsMargins(0, 0, 0, 0)
            _giw_v.setSpacing(8)
            _giw_row = QHBoxLayout()
            _giw_row.setContentsMargins(0, 0, 0, 0)
            _giw_row.setSpacing(10)
            self.gog_combo = NAGOComboBox()
            self.gog_combo.setObjectName("dlgCombo")
            _giw_v.addWidget(self.gog_combo)
            _gog_rescan_btn = QPushButton("Rescan")
            _gog_rescan_btn.setObjectName("secondary")
            _tight_btn(_gog_rescan_btn, 32)
            _gog_rescan_btn.clicked.connect(self._rescan_gog)
            _giw_row.addWidget(_gog_rescan_btn)
            self.gog_hint = QLabel("")
            self.gog_hint.setObjectName("fieldHint")
            _giw_row.addWidget(self.gog_hint, 1)
            _giw_v.addLayout(_giw_row)
            self._gog_stack.addWidget(self._gog_import_widget)
            self._gog_browse_widget = QWidget()
            _gbw_v = QVBoxLayout(self._gog_browse_widget)
            _gbw_v.setContentsMargins(0, 0, 0, 0)
            _gbw_v.setSpacing(4)
            _gbw_row = QHBoxLayout()
            _gbw_row.setContentsMargins(0, 0, 0, 0)
            _gbw_row.setSpacing(8)
            self.gog_exe_input = QLineEdit()
            self.gog_exe_input.setObjectName("dlgInput")
            self.gog_exe_input.setPlaceholderText("Path to game executable…")
            _gbw_v.setSpacing(8)
            _gbw_v.addWidget(self.gog_exe_input)
            _gog_browse_file_btn = QPushButton("Browse…")
            _gog_browse_file_btn.setObjectName("secondary")
            _tight_btn(_gog_browse_file_btn, 32)
            _gog_browse_file_btn.clicked.connect(self._browse_gog_exe)
            _gbw_row.addWidget(_gog_browse_file_btn)
            _gbw_row.addStretch(1)
            _gbw_v.addLayout(_gbw_row)
            self._gog_browse_hint = QLabel("")
            self._gog_browse_hint.setObjectName("fieldHint")
            self._gog_stack.addWidget(self._gog_browse_widget)
            _pgg_v.addWidget(self._gog_stack)

            self._src_stack.addWidget(_pg_gog)   # index 2

            self.exe_hint           = None
            self._row2_stack        = None
            self._proton_install_mode = "browse"
            self._inst_options_row  = None
            self._inst_scale_cb     = None
            self._inst_jp_locale_cb = None

            self.gog_combo.currentIndexChanged.connect(self._on_gog_game_picked)
            self._gog_picked_connected = True

            _EDIT_PAGE = {"native": 0, "proton": 0, "steam": 1, "gog": 2}
            self._src_stack.setCurrentIndex(_EDIT_PAGE.get(cur, 0))
            self._park_lay.addWidget(self._src_stack)
            # Root install folder — BELOW the kind stack so every runner shows
            # it (previously Edit silently recomputed install_dir on save and
            # never displayed it; the value scopes ludusavi territories and
            # upscaler DLL detection). Populated from the DB; empty falls back
            # to the heuristic on save. Per kind:
            #   steam — read-only + Browse disabled: shown for reference, the
            #           path is managed by Steam's library, not by NAGO;
            #   gog   — editable like native/proton;
            #   tool  — hidden (nothing that runs for a tool consumes it; the
            #           hidden field round-trips the DB value on save,
            #           preserving the prefix remap).
            _inst_row = QHBoxLayout()
            _inst_row.setContentsMargins(0, 0, 0, 0)
            _inst_row.setSpacing(8)
            self._install_dir_input = QLineEdit(self.game.get("install_dir") or "")
            self._install_dir_input.setObjectName("dlgInput")
            self._install_dir_input.setPlaceholderText(
                f"{self._noun.capitalize()} install folder")
            self._install_dir_browse_btn = QPushButton("Browse…")
            self._install_dir_browse_btn.setObjectName("secondary")
            _tight_btn(self._install_dir_browse_btn, 32)
            self._install_dir_browse_btn.clicked.connect(self._browse_install_dir)
            # Open folder belongs to the install folder, not the executable.
            self._install_open_btn = QPushButton("Open folder")
            self._install_open_btn.setObjectName("secondary")
            _tight_btn(self._install_open_btn, 32)
            self._install_open_btn.clicked.connect(self._open_install_dir)
            self._install_dir_hint = QLabel("")
            self._install_dir_hint.setObjectName("fieldHint")
            _inst_row.addWidget(self._install_dir_browse_btn)
            _inst_row.addWidget(self._install_open_btn)
            _inst_row.addWidget(self._install_dir_hint)
            _inst_row.addStretch(1)
            _inst_wrap = QWidget()
            _inst_wrap_v = QVBoxLayout(_inst_wrap)
            _inst_wrap_v.setContentsMargins(0, 0, 0, 0)
            _inst_wrap_v.setSpacing(8)
            _inst_wrap_v.addWidget(self._install_dir_input)
            _inst_wrap_v.addLayout(_inst_row)
            if cur == "steam":
                self._install_dir_input.setReadOnly(True)
                self._install_dir_browse_btn.setEnabled(False)
                self._install_dir_browse_btn.setVisible(False)
                self._install_dir_hint.setText("Managed by Steam")
            if self._entity == "tool":
                _inst_wrap.setVisible(False)
            self._park_lay.addWidget(_inst_wrap)
            self._install_dir_widget = _inst_wrap
            # Wine Prefix dropdown — Edit Tool only, added below the (hidden)
            # install-dir row in the same card, per the Add-flow's equivalent.
            self._prefix_dropdown_widget = None
            if self._entity == "tool":
                self._prefix_dropdown_widget = self._build_prefix_dropdown_widget()
                self._park_lay.addWidget(self._prefix_dropdown_widget)

        # Store detection hint — shown below the exe input when a store marker
        # is found (GOG/Epic).  Shared between Add and Edit flows.
        self._store_hint_lbl = QLabel("")
        self._store_hint_lbl.setObjectName("fieldHint")
        self._store_hint_widget = self._store_hint_lbl
        self._store_hint_widget.setVisible(False)
        self._park_lay.addWidget(self._store_hint_widget)

        # Populate pickers only for the entry kind that uses them. Every Add
        # and Edit used to scan all Steam libraries plus Heroic, Lutris and
        # Minigalaxy on open — Heroic title lookups can even hit GOG's API —
        # for a Native or Proton game that shows neither list. Add fills a
        # list when its Import source is picked (_on_import_source_picked).
        if cur == "steam":
            self._populate_steam_games()
        elif cur == "gog":
            self._populate_gog_games()
        if cur == "steam":
            saved_appid = self.game.get("exe_path", "")
            if saved_appid:
                _matched = False
                for i in range(self.steam_combo.count()):
                    if self.steam_combo.itemData(i) == saved_appid:
                        self.steam_combo.setCurrentIndex(i)
                        _matched = True
                        break
                if not _matched:
                    # Heal rows already damaged by the suffix-compounding bug
                    # (the synthetic label leaked into the name via
                    # _on_type_change's DIRECT _on_steam_game_picked call —
                    # signals were blocked, the call wasn't a signal).
                    import re as _re
                    _clean = _re.sub(r"(\s*\(not installed\))+$", "",
                                     self.game.get("name") or "").strip()
                    if _clean and _clean != self.name_input.toPlainText().strip():
                        self.name_input.setPlainText(_clean)
                    # The saved appid is no longer in the installed list
                    # (game uninstalled from Steam). Without this, the combo
                    # silently stayed at index 0: the Edit label showed a
                    # DIFFERENT game, and _save read currentData() — item
                    # 0's appid — silently rewriting this entry onto the
                    # wrong game. A synthetic selected entry fixes both:
                    # label shows the truth, currentData round-trips the
                    # stored appid.
                    self.steam_combo.blockSignals(True)
                    self.steam_combo.addItem(
                        f"{_clean or saved_appid} (not installed)", saved_appid)
                    self.steam_combo.setCurrentIndex(self.steam_combo.count() - 1)
                    self.steam_combo.blockSignals(False)
                    # _on_type_change calls _on_steam_game_picked DIRECTLY
                    # (not via signal) during init — the handler must know
                    # this item is a placeholder, not a user pick, or it
                    # copies the "(not installed)" label into the name field
                    # (which then compounds on every open+save).
                    self._steam_synthetic_appid = saved_appid
            # Edit flow — show label instead of combo; hide rescan
            if self.game and self.game.get("id"):
                name = self.steam_combo.currentText() or saved_appid or "Unknown"
                self._steam_name_lbl.setText(name)
                self.steam_combo.setVisible(False)
                self._steam_name_lbl.setVisible(True)
                self._steam_rescan_btn.setVisible(False)
        elif cur == "gog":
            saved_exe = self.game.get("exe_path", "")
            if saved_exe:
                # Try to find in Heroic/Lutris list first
                _found_in_import = False
                for i in range(self.gog_combo.count()):
                    d = self.gog_combo.itemData(i) or {}
                    if d.get("exe_path") == saved_exe:
                        self.gog_combo.setCurrentIndex(i)
                        _found_in_import = True
                        break
                if not _found_in_import:
                    # Not in Heroic/Lutris — was saved via Browse mode
                    self._set_gog_mode("browse")
                    self.gog_exe_input.setText(saved_exe)
                    # Prime _gog_browse_name so mode switches work correctly.
                    result = scan_install_dir_for_store(saved_exe)
                    self._gog_browse_name = (result["name"] or
                        name_from_path(saved_exe, self.game.get("install_dir") or ""))
                    if result["store"] == "gog":
                        self._set_store_hint("✓ GOG install detected")

        # _src_stack page already set to match `cur` during card construction above.

        # Reset FSR scan guard when exe path changes — harmless no-op in Add flow.
        self.exe_input.editingFinished.connect(self._run_fsr_scan)

        # ── Proton selector + prefix tool buttons ─────────────────────────
        default_proton = self.game.get("proton_path") or self.config.get("default_proton", "")

        # Build Winecfg + Winetricks buttons first — passed into ProtonComboBox
        # so they sit inline on the same row as the combo and Rescan button.
        self._winecfg_btn = QPushButton()
        self._winecfg_btn.setIcon(ph_icon("paint-brush", 22))
        self._winecfg_btn.setObjectName("secondary")
        self._winecfg_btn.setToolTip(f"Winecfg — configure this {self._noun}'s Wine prefix")
        self._winecfg_btn.setFixedSize(36, 36)
        self._winecfg_btn.clicked.connect(self._run_winecfg)

        self._winetricks_btn = QPushButton()
        self._winetricks_btn.setIcon(ph_icon("wrench", 22))
        self._winetricks_btn.setObjectName("secondary")
        self._winetricks_btn.setToolTip("Winetricks — install DLLs and runtimes into this prefix")
        self._winetricks_btn.setFixedSize(36, 36)
        self._winetricks_btn.clicked.connect(self._run_winetricks)

        self._run_in_prefix_btn = QPushButton()
        self._run_in_prefix_btn.setIcon(ph_icon("file-archive", 22))
        self._run_in_prefix_btn.setObjectName("secondary")
        self._run_in_prefix_btn.setToolTip("Run executable in prefix — install software (e.g. Ubisoft Connect)\ninto this game's Wine prefix")
        self._run_in_prefix_btn.setFixedSize(36, 36)
        self._run_in_prefix_btn.clicked.connect(lambda: self._run_exe_in_prefix())
        if self.game:
            # Edit: the three sit on their own row under the Proton combo, wide
            # enough to carry a label.
            for _b, _bt in ((self._winecfg_btn, "Winecfg"),
                            (self._winetricks_btn, "Winetricks"),
                            (self._run_in_prefix_btn, "Run in prefix")):
                _b.setMinimumSize(0, 40)
                _b.setMaximumSize(16777215, 40)
                _b.setStyleSheet("padding-left: 6px; padding-right: 6px;")
                _b.setText(f"  {_bt}")
            # Labelled buttons use 18 px glyphs (same as _set_prefix_run_button_state
            # and the other labelled buttons) — rendered at 18, not a 22 px
            # glyph scaled down, which blurs.
            for _b, _ic in ((self._winecfg_btn, "paint-brush"),
                            (self._winetricks_btn, "wrench"),
                            (self._run_in_prefix_btn, "file-archive")):
                _b.setIcon(ph_icon(_ic, 18))
                _b.setIconSize(QSize(18, 18))

        # show_wine: Tools only — Add-Tool flow (self._as_tool) or editing an
        # existing tool (stored is_tool=1). The Settings default-Proton picker
        # (separate ProtonComboBox instantiation) never passes this.
        self.proton_selector = ProtonComboBox(
            default_proton,
            extra_buttons=[self._winecfg_btn, self._winetricks_btn, self._run_in_prefix_btn],
            config=self.config,
            compact_rescan=not self.game.get("id"),
            show_wine=(self._as_tool or bool(self.game.get("is_tool"))),
            stacked=True,
        )

        self._park_lay.addWidget(self.proton_selector)
        # Re-evaluate Winetricks availability whenever the Proton selection changes —
        # winetricks only works on protonfixes-bundling builds, not plain Valve Proton.
        self.proton_selector.combo.currentIndexChanged.connect(
            lambda: self._sync_winetricks_for_proton()
        )

        # ── Add flow: hide all three prefix tools ─────────────────────────────
        # Winecfg/Winetricks need an initialised prefix that doesn't exist yet,
        # and Run in Prefix is fully superseded here by the Installed / Run
        # installer switch (same _run_exe_in_prefix engine, plus the
        # Scale / Japanese-locale options, installer-vs-game classification and
        # exe auto-fill). Tools and launchers now have the dedicated Tools flow,
        # which was the original reason Run in Prefix lived on this row.
        #
        # HIDE, not disable: these are unavailable for the whole Add flow, not
        # momentarily. A permanently greyed button reads as "try again later"
        # and teaches nothing. The widgets are still constructed and kept alive
        # (build-but-hide) because _run_exe_in_prefix falls back to
        # `self._run_in_prefix_btn` for its running/Stop visual state.
        # _sync_winetricks_for_proton only ever touches setEnabled(), never
        # setVisible(), so it cannot un-hide these behind our back.
        #
        # Edit flow is untouched — that's where prefix maintenance lives
        # (reinstall, repair, winetricks a saved tool's prefix).
        if not self.game.get("id"):
            for _b in (self._winecfg_btn, self._winetricks_btn, self._run_in_prefix_btn):
                _b.setVisible(False)
                _b.setEnabled(False)
        else:
            # Saved game: prefix exists, so apply the Proton-capability gate to winetricks.
            self._sync_winetricks_for_proton()

        # ── HDR checkbox ────────────────────────────────────────────────────
        # Lives in the dialog footer (added near the Cancel/Save row below), not
        # in a body card — keeps it visible from both tabs and frees General-tab
        # space. The detected-monitor list, which used to sit inline beside the
        # box, is now appended to the tooltip (the footer has no room for a label).
        _hdr_enabled = bool(self.game.get("hdr_enabled", 0) if self.game else 0)
        self._hdr_cb = NAGOCheckBox("Enable HDR")
        self._hdr_cb.setChecked(_hdr_enabled)
        # Base tooltip text — the monitor scan result is appended to this after a
        # scan, so we keep the base around to rebuild the full tooltip each time.
        self._hdr_tooltip_base = (
            "Enables HDR + wide colour gamut on all HDR-capable monitors before the\n"
            "game starts, and restores SDR on exit.\n"
            "KDE Plasma: uses kscreen-doctor.\n"
            "GNOME 48+:  uses gdctl.\n"
            "Silently skipped if the required tool is not found.\n"
            "\n"
            "Applies to all game types, Steam included — flips the monitor at the\n"
            "OS level regardless of who starts the game. For Proton/GOG it also sets\n"
            "PROTON_ENABLE_WAYLAND=1 and PROTON_ENABLE_HDR=1 so the runtime emits\n"
            "HDR signals."
        )
        self._hdr_cb.setToolTip(self._hdr_tooltip_base)

        def _hdr_scan_monitors():
            # Off-thread scan: kscreen-doctor / gdctl + EDID reads can take a
            # few hundred ms or hit a 3s timeout, which used to freeze the
            # dialog. The worker is parentless (Qt would otherwise destroy it
            # before accept/reject teardown) and kept alive via a class-level
            # set until finished; the result slot tolerates the dialog being
            # closed mid-scan via try/except RuntimeError on the widget.
            _worker = _HDRScanWorker()
            _HDRScanWorker._keepalive.add(_worker)

            def _on_done(items):
                if items:
                    _detected = "Detected HDR-capable monitors:\n  " + "\n  ".join(items)
                else:
                    _detected = "No HDR-capable monitors detected."
                try:
                    self._hdr_cb.setToolTip(self._hdr_tooltip_base + "\n\n" + _detected)
                except RuntimeError:
                    # Dialog destroyed mid-scan — drop the result silently.
                    pass

            def _on_finished():
                _HDRScanWorker._keepalive.discard(_worker)

            _worker.result_ready.connect(_on_done)
            _worker.finished.connect(_on_finished)
            _worker.finished.connect(_worker.deleteLater)
            _worker.start()

        def _on_hdr_toggled(enabled: bool):
            if enabled:
                _hdr_scan_monitors()
            # HDR requires PROTON_ENABLE_WAYLAND=1 — keep the Wayland checkbox in sync
            self._sync_upscale_conflicts()

        self._hdr_cb.toggled.connect(_on_hdr_toggled)

        # If already enabled on open, populate the tooltip — but defer to the
        # next event loop tick so the dialog paints first. The scan itself now
        # runs on a worker thread, so the dialog stays responsive throughout.
        if _hdr_enabled:
            QTimer.singleShot(0, _hdr_scan_monitors)

        # ── Gamescope checkbox — created here, before _on_type_change fires.
        _gs_enabled = bool(self.game.get("gamescope_enabled", 0) if self.game else 0)
        self._gamescope_cb = NAGOCheckBox("Gamescope")
        self._gamescope_cb.setChecked(_gs_enabled)
        self._gamescope_cb.setToolTip(
            "Wraps the launch command with gamescope.\n"
            "Resolution is auto-detected from your primary screen.\n"
            "When HDR is also on: adds --hdr-enabled and injects DXVK_HDR=1.\n"
            "Requires gamescope to be installed (dnf install gamescope).\n"
            "Not applied to Steam-type games."
        )
        # Disable + grey the checkbox at dialog init if gamescope isn't installed.
        # Saves the user from checking it and only discovering at launch that it
        # was silently skipped. We stash the original DB value in
        # _gs_missing_pref so a user's preference isn't silently lost on save
        # just because they happened to open the dialog while gamescope was
        # uninstalled — the save path honours the stash when it exists.
        if not shutil.which("gamescope"):
            self._gs_missing_pref = _gs_enabled
            self._gamescope_cb.setChecked(False)
            self._gamescope_cb.setEnabled(False)
            self._gamescope_cb.setToolTip(
                "Gamescope is not installed.\n"
                "Install via:  dnf install gamescope\n"
                "Then reopen this dialog."
            )

        # Gamescope on/off changes whether HDR needs PROTON_ENABLE_WAYLAND —
        # re-sync the Wayland checkbox whenever gamescope is toggled.
        self._gamescope_cb.toggled.connect(lambda _: self._sync_upscale_conflicts())

        # ── MangoHud checkbox — forces MANGOHUD=1/0 at launch, overriding
        # both global and per-game env vars (the most specific layer wins).
        # Same missing-binary stash pattern as Gamescope above. Only acts when
        # checked (force-enables MANGOHUD); unchecked leaves global/per-game
        # env vars in control.
        _mh_enabled = bool(self.game.get("mangohud_enabled", 0) if self.game else 0)
        self._mangohud_cb = NAGOCheckBox("MangoHud")
        self._mangohud_cb.setChecked(_mh_enabled)
        self._mangohud_cb.setToolTip(
            "Forces the MangoHud performance overlay on for this game.\n"
            "Overrides MANGOHUD set in global or per-game environment variables.\n"
            "Unchecked: existing MANGOHUD settings (or none) apply as normal.\n"
            "Requires MangoHud to be installed."
        )
        self._mh_tooltip = self._mangohud_cb.toolTip()  # restored by _sync_mangohud_state
        if not shutil.which("mangohud"):
            self._mh_missing_pref = _mh_enabled
            self._mangohud_cb.setChecked(False)
            self._mangohud_cb.setEnabled(False)
            self._mangohud_cb.setToolTip(
                "MangoHud is not installed.\n"
                "Install via your distro's package manager.\n"
                "Then reopen this dialog."
            )

        # ── FPS limit dropdown — sets MANGOHUD_CONFIG=fps_limit=N at launch.
        # Per-launch env var, takes priority over MangoHud.conf, and doesn't
        # touch the global config file at all. Only meaningful when MangoHud
        # is actually loaded, so it's disabled whenever the checkbox above is
        # unchecked (mirrors the upscale-model combo's enable-follows-checkbox
        # pattern). The choice is the STARTING cap: the config file's own
        # fps_limit list follows it, so Shift+F1 still cycles in-game.
        _FPS_LIMITS = [
            (0,   "Unlimited"),
            (30,  "30 FPS"),
            (60,  "60 FPS"),
            (90,  "90 FPS"),
            (120, "120 FPS"),
            (144, "144 FPS"),
            (165, "165 FPS"),
            (240, "240 FPS"),
        ]
        self._fps_limit_combo = NAGOComboBox()
        self._fps_limit_combo.setObjectName("dlgCombo")
        for _fv, _fl in _FPS_LIMITS:
            self._fps_limit_combo.addItem(_fl, userData=_fv)
        _saved_fps = int((self.game.get("fps_limit", 0) if self.game else 0) or 0)
        for _i in range(self._fps_limit_combo.count()):
            if self._fps_limit_combo.itemData(_i) == _saved_fps:
                self._fps_limit_combo.setCurrentIndex(_i)
                break
        # Usable with the switch off too: MangoHud then runs with its HUD
        # hidden, just for the cap (mangohud_add_no_display).
        self._fps_limit_combo.setEnabled(self._mangohud_cb.isEnabled())
        self._fps_limit_combo.setToolTip(
            "Starting frame-rate cap via MangoHud, for this game only.\n"
            "Shift+F1 in-game cycles from this value through the fps_limit\n"
            "list in your MangoHud config, then 240. Does not modify\n"
            "MangoHud.conf. With MangoHud off, the cap still applies\n"
            "and the HUD stays hidden (Right Shift+F12 shows it)."
        )
        self._fps_tooltip = self._fps_limit_combo.toolTip()  # restored by _sync_mangohud_state
        self._mangohud_cb.toggled.connect(lambda _c: self._sync_mh_desc())
        self._fps_limit_combo.currentIndexChanged.connect(lambda _i: self._sync_mh_desc())

        # ── Display controls ──────────────────────────────────────────────
        for _w in (self._hdr_cb, self._gamescope_cb, self._mangohud_cb,
                   self._fps_limit_combo):
            self._park_lay.addWidget(_w)
        # Save Backups — a saved entry only.
        if self.game.get("id"):
            self._build_backup_card()

        # ── Steam Launch Options generator (Steam entries only) ───────────────
        # Translators, not control panels. Nothing on these three cards changes
        # how NAGO launches anything — every widget's only job is to compose
        # the one-line string in the last card, which the user pastes into
        # Steam > Properties > General > Launch Options.
        #
        # NAGO cannot inject into a Steam launch: the launch is
        # `steam://rungameid/<appid>`, so Steam owns the process and there is
        # nothing to attach an environment to. That is why the args/env/hooks
        # cards are hidden for Steam. These give back the subset Steam itself
        # can act on.
        #
        # INCLUSION RULE: a control appears only if Steam (or the wrapper named
        # in the string) actually reads what it emits. Deliberately absent,
        # with reasons, so nobody "restores" them later:
        #   PROTONPATH               Steam picks the runner from its own
        #                            compatibility dropdown; the var is ignored.
        #   WINEPREFIX /
        #   STEAM_COMPAT_DATA_PATH   Steam owns compatdata and sets these.
        #   GAMEID / STORE /
        #   PROTONFIXES_DISABLE      umu-only. Valve's Proton never reads them.
        #   PROTON_VERB /
        #   STEAM_COMPAT_LIBRARY_PATHS  set by Steam itself.
        #   pre/post-launch hooks    no mechanism exists in a launch-options
        #                            string.
        # FSR4 Upgrade and OptiScaler were on this exclusion list until
        # 06-09 on the belief that they emit WINEDLLOVERRIDES and need DLLs
        # placed inside compatdata by hand. They do not: PROTON_FSR4_UPGRADE
        # and PROTON_USE_OPTISCALER are read by the Proton build itself, which
        # does the fetching and injecting. Confirmed by grep across installed
        # builds (see the OptiScaler tooltip in the Proton/umu card): parsed by
        # Proton-CachyOS and GE-Proton 11+, absent from GE-Proton 10-14,
        # UMU-Proton and upstream Valve Proton. Select one of the two in
        # Steam's compatibility dropdown and the launch-options route works.

        def _so_cb(label, width, tip=""):
            _c = NAGOCheckBox(label)
            _c.setPinnedWidth(width)
            if tip:
                _c.setToolTip(tip)
            return _c

        # Gamescope — a wrapper command that brackets %command%, not a Proton
        # environment variable.
        self._st_gamescope = _so_cb(
            "Enable", 92,
            "Wraps the command: gamescope -W <w> -H <h> -r <hz> -f -- %command%")

        # Resolution is BAKED IN, unlike NAGO's own launch path which re-reads
        # it from the display every time. A launch-options string is static
        # text — it cannot probe anything — so these three fields prefill from
        # the current display once and are then the user's to edit. Without
        # that, changing monitor would silently leave a wrong resolution
        # pasted in Steam.
        #
        # The probe is LAZY (_prefill_steam_gs_res, called from _on_type_change
        # for Steam entries only). Doing it during _build() cost a
        # `kscreen-doctor -o` subprocess — on the UI thread, with a 3s timeout —
        # every time ANY Add/Edit dialog was constructed.
        def _st_num(val, width=88, tip=""):
            _e = QLineEdit(str(val))
            _e.setObjectName("dlgInput")
            _e.setFixedWidth(width)
            _e.setValidator(QIntValidator(1, 32767, self))
            if tip:
                _e.setToolTip(tip)
            return _e

        self._st_gs_prefilled = False
        # "<w>x<h>@<r>" that the display probe last wrote into the three fields.
        # Persisted in the blob; see _prefill_steam_gs_res for what it is for.
        self._st_gs_probed = ""
        self._st_gs_w = _st_num("", tip="gamescope -W (output width in physical pixels)")
        self._st_gs_h = _st_num("", tip="gamescope -H (output height in physical pixels)")
        self._st_gs_r = _st_num("", tip="gamescope -r (refresh rate in Hz)")

        # HDR is NOT gated on gamescope. A Proton build carrying the Wayland
        # driver (Proton-CachyOS, TKG, GE with it enabled) reaches HDR directly
        # through the compositor with PROTON_ENABLE_WAYLAND=1.
        #
        # The two routes need DIFFERENT and mutually exclusive variables, which
        # is why _rebuild_steam_opts branches on the gamescope box rather than
        # emitting one fixed set:
        #   with gamescope     DXVK_HDR=1 + --hdr-enabled
        #   without gamescope  PROTON_ENABLE_WAYLAND=1 PROTON_USE_WAYLAND=1
        #                      PROTON_ENABLE_HDR=1 PROTON_USE_HDR=1
        # Both sets are copied from build_umu_env's HDR branch so a Steam entry
        # asks for HDR exactly the way a Proton entry does. ENABLE_HDR_WSI is
        # NOT emitted at all: it belongs to the vk-hdr-layer, which is now only
        # needed by NVIDIA users on drivers older than 595.58.03.
        # No switch of its own: the Edit layout ties it to the Display HDR box.
        self._st_hdr = _so_cb("HDR", 64)

        self._st_mangohud = _so_cb("MangoHud", 0, "Emits MANGOHUD=1")
        self._st_fps_combo = NAGOComboBox()
        self._st_fps_combo.setObjectName("dlgCombo")
        for _fl, _fv in (("Off", 0), ("30", 30), ("60", 60), ("72", 72),
                         ("90", 90), ("120", 120), ("144", 144), ("165", 165), ("240", 240)):
            self._st_fps_combo.addItem(_fl, userData=_fv)
        self._st_fps_combo.setFixedWidth(88)
        self._st_fps_combo.setToolTip(
            "Emits MANGOHUD_CONFIG=read_cfg,fps_limit=N+<your list>+240: N is\n"
            "the starting cap, followed by the fps_limit list in your global\n"
            "MangoHud.conf and 240, so Shift+F1 still cycles. Requires MangoHud\n"
            "ticked — the config var does nothing on its own.\n"
            "read_cfg is not optional: MangoHud honours it only as the first\n"
            "parameter, and without it MANGOHUD_CONFIG replaces your config\n"
            "file rather than adding to it.")

        # ntsync is a three-way value, not a checkbox. On the Proton builds
        # that carry ntsync it is OPT-IN (PROTON_USE_NTSYNC=1 turns it on,
        # PROTON_NO_NTSYNC=1 forces it off). NAGO's own card offers just the
        # disable because NAGO pins its own runners; Steam's runner is
        # whatever the user picked in Steam, so both directions are meaningful.
        # The Edit layout shows it as a switch (auto/on ↔ off).
        #
        # "off" emits BOTH vars. Not redundancy: the usual way to enable
        # ntsync is exporting PROTON_USE_NTSYNC=1 from a shell profile, and
        # Steam inherits the shell it was started from — so a leftover USE=1
        # can re-enable it straight after NO=1 asked for it off, depending on
        # which name the build checks.
        self._st_ntsync_combo = NAGOComboBox()
        for _lbl_t, _val in (("ntsync auto", ""), ("ntsync on", "on"),
                             ("ntsync off", "off")):
            self._st_ntsync_combo.addItem(_lbl_t, userData=_val)

        self._st_no_esync = _so_cb("No Esync", 0, "Emits PROTON_NO_ESYNC=1")
        self._st_no_fsync = _so_cb("No Fsync", 0, "Emits PROTON_NO_FSYNC=1")
        self._st_wow64 = _so_cb(
            "wow64", 0,
            "Emits PROTON_USE_WOW64=1 — new wow64 path for 32-bit games.")
        self._st_jp_locale = _so_cb("JP locale", 0)
        self._st_legacy_dx = _so_cb("Legacy DirectX", 0, _LEGACY_DX_TIP)
        # HOST_LC_ALL, not LC_ALL or a bare LANG. Modern Proton starts Wine
        # with LC_ALL=C, which swallows a LANG set in launch options;
        # HOST_LC_ALL is the documented way to have Proton set the locale
        # itself. LANG rides along for the non-Wine side of the container.
        self._st_jp_locale.setToolTip(
            "Emits HOST_LC_ALL=ja_JP.UTF-8 and LANG=ja_JP.UTF-8.\n"
            "HOST_LC_ALL is required: current Proton starts Wine with\n"
            "LC_ALL=C, which ignores a bare LANG set in launch options.\n"
            "The ja_JP.UTF-8 locale must exist on the host.")

        # ── Upscaling ─────────────────────────────────────────────────────────
        # Both of these are handled by the Proton build itself when it sees the
        # variable — nothing has to be staged in the prefix first — so they
        # travel in a launch-options string exactly like the sync flags above.
        # Needs Proton-CachyOS or GE-Proton 11+ selected as the game's
        # compatibility tool in Steam; the vars are inert on anything else.
        # Each combo's "Off" entry is the disabled state; the Edit layout puts
        # a switch in front of it (_v2_bind_steam_combo).
        #
        # "Auto" emits PROTON_FSR4_UPGRADE=1, which is the variable's original
        # boolean form — 1 fetches the latest known-good DLL. Recent builds
        # restrict the pinned versions they will download, and AMD has
        # delisted several of the 4.0.x DLLs from its symbol server, so a
        # specific version can simply fail to fetch where Auto succeeds. A pin
        # goes in the Env box, which the generator emits last so it wins.
        self._st_fsr4_combo = NAGOComboBox()
        self._st_fsr4_combo.addItem("Off", userData="")
        self._st_fsr4_combo.addItem("Auto", userData="1")

        self._st_opti_combo = NAGOComboBox()
        self._st_opti_combo.setObjectName("dlgCombo")
        self._st_opti_combo.addItem("Off", userData="")
        # "Auto" emits PROTON_USE_OPTISCALER=1 and NO name, leaving protonfixes
        # on its own default — upscalers.py reads
        # env.get('PROTON_OPTISCALER_NAME', 'dxgi.dll'), so omitting the name is
        # not "no hijack", it is dxgi.dll chosen by the thing that knows which
        # symlinks it installed.
        #
        # Prefer it here. Steam launches these games itself, so NAGO can't put
        # its own OptiScaler beside the exe at launch the way it does for
        # Proton/GOG entries: Steam entries keep Proton's prefix-wide one.
        # A Steam entry has no prefix path for NAGO to read and Steam owns
        # compatdata, so nothing here can be checked. Naming a symlink the
        # installed package didn't ship fails silently — no error, no log
        # line, OptiScaler simply never loads — hence only the four names
        # Proton's package has shipped (seen on disk 02-09-2026).
        self._st_opti_combo.addItem("Auto", userData="auto")
        for _dll in ("dxgi.dll", "d3d12.dll", "dbghelp.dll", "winmm.dll"):
            self._st_opti_combo.addItem(_dll, userData=_dll)
        # 133, not less: that is the widest entry ("dbghelp.dll", 78px of text)
        # plus the 55px of arrow and padding the dlgCombo style adds.
        self._st_opti_combo.setFixedWidth(133)
        self._st_opti_combo.setToolTip(
            "Auto — PROTON_USE_OPTISCALER=1 only. protonfixes then uses its own\n"
            "       default of dxgi.dll. Start here.\n"
            "A name — also emits PROTON_OPTISCALER_NAME=<dll>, overriding it.\n"
            "Redirects in-game upscaler calls (DLSS/XeSS/FSR); pulls DLSS and\n"
            "XeSS into the prefix (~300 MB).\n"
            "Only pick a name if dxgi.dll is shadowed by a dxgi.dll shipped in\n"
            "the game's own folder — that one wins on DLL search order and\n"
            "OptiScaler never initialises. A name whose symlink the installed\n"
            "package doesn't have fails silently the same way, and unlike the\n"
            "Proton card this one cannot check: a Steam entry has no prefix\n"
            "path for NAGO to read.")

        # ── The generated line ────────────────────────────────────────────────
        self._st_env_input = QLineEdit()
        self._st_env_input.setObjectName("dlgInputMono")
        self._st_env_input.setPlaceholderText("e.g. PROTON_LOG=1 DXVK_HUD=fps")
        self._st_env_input.setToolTip(
            "Extra VAR=value pairs, space separated. Emitted after the\n"
            "generated vars, so a duplicate here wins.")
        self._st_args_input = QLineEdit()
        self._st_args_input.setObjectName("dlgInputMono")
        self._st_args_input.setPlaceholderText("e.g. -novid +exec user.cfg")
        self._st_args_input.setToolTip(
            "Appended after %command%, so the game receives them as argv.")
        # Read-only and wrapping, but the CONTENT is a single logical line
        # with no newline in it. The wrap is WidgetWidth (visual only), so
        # both the copy button and a manual Ctrl+A/Ctrl+C hand Steam exactly
        # one line, which is all its Launch Options field accepts.
        self._st_output = QTextEdit()
        self._st_output.setObjectName("dlgInputMono")
        self._st_output.setReadOnly(True)
        self._st_output.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        self._st_output.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._st_output.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._st_output.setMinimumHeight(56)
        self._st_output.setSizePolicy(QSizePolicy.Policy.Expanding,
                                      QSizePolicy.Policy.Expanding)
        self._st_output.setToolTip(
            "One line. Paste into Steam → Properties → General → Launch Options.")
        self._st_copy_btn = QPushButton()
        self._st_copy_btn.setIcon(ph_icon("copy", 22))
        self._st_copy_btn.setObjectName("secondary")
        self._st_copy_btn.setFixedWidth(52)
        self._st_copy_btn.setToolTip(self._STEAM_OPTS_COPY_TIP)
        self._st_copy_btn.clicked.connect(self._on_steam_opts_copy)
        for _w in (self._st_gamescope, self._st_gs_w, self._st_gs_h, self._st_gs_r,
                   self._st_hdr, self._st_mangohud, self._st_fps_combo,
                   self._st_ntsync_combo, self._st_no_esync, self._st_no_fsync,
                   self._st_wow64, self._st_jp_locale, self._st_legacy_dx,
                   self._st_fsr4_combo, self._st_opti_combo, self._st_env_input,
                   self._st_args_input, self._st_output, self._st_copy_btn):
            self._park_lay.addWidget(_w)

        # Restore saved state, then wire every control to the regenerator.
        self._load_steam_opts_state(
            (self.game or {}).get("steam_opts", "") if self.game else "")
        for _w in (self._st_no_esync, self._st_no_fsync,
                   self._st_wow64, self._st_jp_locale, self._st_legacy_dx,
                   self._st_mangohud, self._st_gamescope, self._st_hdr):
            _w.toggled.connect(self._rebuild_steam_opts)
        for _c in (self._st_fps_combo, self._st_ntsync_combo,
                   self._st_fsr4_combo, self._st_opti_combo):
            _c.currentIndexChanged.connect(self._rebuild_steam_opts)
        for _w in (self._st_gs_w, self._st_gs_h, self._st_gs_r,
                   self._st_env_input, self._st_args_input):
            _w.textChanged.connect(self._rebuild_steam_opts)
        # A whole launch line pasted into either field gets split into the
        # right ones (see _st_split_pasted_line).
        self._st_env_input.textChanged.connect(
            lambda *_: self._st_split_pasted_line(self._st_env_input))
        self._st_args_input.textChanged.connect(
            lambda *_: self._st_split_pasted_line(self._st_args_input))
        # Gate the two dependent controls in the UI as well as in the emitter.
        # _rebuild_steam_opts already refuses to emit HDR without gamescope and
        # a fps_limit without MangoHud; without these the widgets would still
        # look tickable, which is the "it saved so it must have applied"
        # failure this whole card exists to avoid.
        # The FPS cap is usable with MangoHud off (hidden HUD, see
        # _rebuild_steam_opts); the switch's subtitle says which.
        self._st_mangohud.toggled.connect(lambda _c: self._sync_mh_desc())
        self._st_fps_combo.currentIndexChanged.connect(lambda _i: self._sync_mh_desc())

        self._rebuild_steam_opts()

        # Launch arguments — appended to the game's executable as argv
        self.launch_args_input = QLineEdit(self.game.get("launch_args", "") if self.game else "")
        self.launch_args_input.setObjectName("dlgInputMono")
        self.launch_args_input.setPlaceholderText("e.g. -windowed -novid -skipintro")
        self.launch_args_input.setToolTip("Appended to the game's executable as command-line arguments.\nIgnored for Steam-type games (Steam manages launch options itself).")
        self._park_lay.addWidget(self.launch_args_input)

        # NW.js override checkbox — both layouts show it beside the executable
        # it redirects. The user's launch args pass through to NW.js unchanged.
        # Add ticks it from the detection prompt; this is how you change your
        # mind later, or tick it on an entry added before the feature existed.
        self._use_nwjs_cb = NAGOCheckBox("Run through the NW.js runtime")
        self._use_nwjs_cb.setChecked(bool((self.game or {}).get("use_nwjs", 0)))
        self._use_nwjs_cb.setToolTip(
            "RPG Maker MV/MZ games are NW.js apps, so a Windows-only build can\n"
            "run on a Linux NW.js runtime — no Wine prefix, and markedly faster.\n"
            "\n"
            "exe_path is unchanged — this only redirects what gets executed. If\n"
            "the runtime is missing or cleared, the game falls back to Proton on\n"
            "its own, prefix and all — nothing to fix.\n"
            "\n"
            "Runtime path: Settings \u25b8 Tools.\n"
            "MangoHud is unavailable while this is on (it hangs NW.js).\n"
            "Roughly one game in five fails on case-sensitive asset paths; untick\n"
            "this if the game shows a black screen or 'Failed to load: img/...'.")
        self._use_nwjs_cb.toggled.connect(lambda _c: self._refresh_nwjs_pill())
        # The Edit nav's Proton page tracks this box — see _sync_wine_toggle_state.
        # getattr because _sync_wine_toggle_state is assigned further down in
        # _build; the connection fires only on user interaction, long after
        # both exist.
        self._use_nwjs_cb.toggled.connect(
            lambda _c: (getattr(self, "_sync_wine_toggle_state", lambda: None)()))
        # MangoHud can't run inside NW.js — grey it out with the box.
        self._use_nwjs_cb.toggled.connect(lambda _c: self._sync_mangohud_state())
        self._park_lay.addWidget(self._use_nwjs_cb)

        # Environment variables — KEY=VALUE pairs, space-separated
        self.env_vars_input = QLineEdit(self.game.get("env_vars", "") if self.game else "")
        self.env_vars_input.setObjectName("dlgInputMono")
        self.env_vars_input.setPlaceholderText("e.g. PROTON_LOG=1 DXVK_HUD=fps MANGOHUD=1")
        self.env_vars_input.setToolTip("Prepended to the launch command.\nUseful for DXVK/VKD3D tuning, Proton flags, MangoHud, FSR overrides.\nQuote values with spaces.")
        self._park_lay.addWidget(self.env_vars_input)

        # Launch hooks — pre/post commands
        self.pre_launch_input = QLineEdit(self.game.get("pre_launch_cmd", "") if self.game else "")
        self.pre_launch_input.setObjectName("dlgInputMono")
        self.pre_launch_input.setPlaceholderText("Pre-launch command")
        self.pre_launch_input.setToolTip("Runs once before the game starts.")
        self._park_lay.addWidget(self.pre_launch_input)

        self.post_exit_input = QLineEdit(self.game.get("post_exit_cmd", "") if self.game else "")
        self.post_exit_input.setObjectName("dlgInputMono")
        self.post_exit_input.setPlaceholderText("Post-exit command")
        self.post_exit_input.setToolTip("Runs once after the game exits.")
        self._park_lay.addWidget(self.post_exit_input)

        # Store page — direct URL to the game's store/product page (GOG,
        # itch.io, Ren'Py page, …). Not offered for Steam: that URL is a pure
        # function of the appid and is computed in GameCard's context menu.
        self.store_url_input = QLineEdit(self.game.get("store_url", "") if self.game else "")
        self.store_url_input.setObjectName("dlgInputMono")
        self.store_url_input.setPlaceholderText("e.g. https://store.steampowered.com/app/1091500")
        self.store_url_input.setToolTip("Direct link to the game's store or product page.\nAdds an \"Open Store Page\" entry to the game's right-click menu.")
        self._park_lay.addWidget(self.store_url_input)

        # ── Proton compatibility toggles ──────────────────────────────────────
        _vd_saved       = (self.game.get("video_decode_mode", "default") if self.game else "default") or "default"
        _wined3d_active = bool(self.game.get("use_wined3d",  0) if self.game else 0)
        _wow64_active   = bool(self.game.get("use_wow64",    0) if self.game else 0)
        _wayland_active = bool(self.game.get("use_wayland",  0) if self.game else 0)

        self._use_gstreamer_cb = NAGOCheckBox("Force GStreamer")
        self._use_gstreamer_cb.setChecked(_vd_saved == "winegstreamer")
        self._use_gstreamer_cb.setToolTip(
            "Sets PROTON_MEDIA_FORCE_GST=1 — use winegstreamer instead of the default winedmo backend.\n"
            "Useful for games with video that worked in Proton 9 but broke in Proton 10+.\n\n"
            "Confirmed present only on Proton-CachyOS builds — GE-Proton and\n"
            "UMU-Proton have no equivalent, so this has no effect there."
        )
        self._use_wined3d_cb = NAGOCheckBox("wined3d")
        self._use_wined3d_cb.setChecked(_wined3d_active)
        self._use_wined3d_cb.setToolTip("Sets PROTON_USE_WINED3D=1 — use OpenGL-based wined3d\ninstead of Vulkan/DXVK for d3d11/d3d10")

        self._use_wow64_cb = NAGOCheckBox("wow64")
        self._use_wow64_cb.setChecked(_wow64_active)
        self._legacy_dx_cb = NAGOCheckBox("Legacy DirectX")
        self._legacy_dx_cb.setChecked(bool(self.game.get("legacy_dx", 0) if self.game else 0))
        self._legacy_dx_cb.setToolTip(_LEGACY_DX_TIP)
        self._use_wow64_cb.setToolTip("Sets PROTON_USE_WOW64=1 — enables wow64 for running\n32-bit games on 64-bit Wine")

        self._use_wayland_cb = NAGOCheckBox("Wayland")
        self._use_wayland_cb.setChecked(_wayland_active)
        self._use_wayland_cb.setToolTip("Sets PROTON_ENABLE_WAYLAND=1 — use the native Wayland backend\ninstead of X11/XWayland")
        # Remember the user's intended Wayland state. When AI upscaling is enabled it
        # force-disables this box (the upscaler forces XWayland), so we stash the real
        # preference here and restore it if upscaling is turned back off. blockSignals
        # around programmatic setChecked keeps this handler firing only on genuine clicks.
        self._wayland_user_pref = _wayland_active
        self._use_wayland_cb.toggled.connect(
            lambda c: setattr(self, "_wayland_user_pref", c)
        )

        _jp_active = bool(self.game.get("vn_jp_locale", 0) if self.game else 0)
        _no_esync  = bool(self.game.get("no_esync",     0) if self.game else 0)
        _no_fsync  = bool(self.game.get("no_fsync",     0) if self.game else 0)
        _no_ntsync = bool(self.game.get("no_ntsync",    0) if self.game else 0)

        self._vn_jp_locale_cb = NAGOCheckBox("Japanese locale")
        self._vn_jp_locale_cb.setChecked(_jp_active)
        self._vn_jp_locale_cb.setToolTip("Appends LANG=ja_JP.UTF-8  HOST_LC_ALL=ja_JP.UTF-8  LANGUAGE=ja_JP\nto environment at launch")

        # The "*" legacy marker was removed 02-09-2026. It was added on the
        # strength of Valve's proton_11.0 README (which does list
        # PROTON_NO_ESYNC among the obsoleted options), but that README only
        # describes UPSTREAM Proton. Hardware grep of the actual installed
        # Proton-CachyOS script shows it fully live:
        #     check_environment("PROTON_NO_ESYNC", "noesync")   → compat flag
        #     if "noesync" in compat_config: env["WINEESYNC"] = "0"
        # GE-Proton parses it too (grep-confirmed in an earlier session). So on
        # every runner NAGO actually targets the option works, and an asterisk
        # reading "this does nothing" was actively misleading. Do not re-add it
        # without re-grepping the runner in question.
        self._no_esync_cb = NAGOCheckBox("No esync")
        self._no_esync_cb.setChecked(_no_esync)
        self._no_esync_cb.setToolTip(
            "Sets PROTON_NO_ESYNC=1 — disable eventfd-based in-process synchronization.\n"
            "Try if games hang or crash on launch.\n\n"
            "Live on GE-Proton and Proton-CachyOS, which both parse it and force\n"
            "WINEESYNC=0. Upstream Valve Proton obsoleted it in 11.0 and ignores it\n"
            "there — inert, never harmful, so it is always safe to leave set.")

        self._no_fsync_cb = NAGOCheckBox("No fsync")
        self._no_fsync_cb.setChecked(_no_fsync)
        self._no_fsync_cb.setToolTip("Sets PROTON_NO_FSYNC=1 — disable futex-based in-process synchronization.\nTry if esync alone doesn't fix hangs.")

        self._no_ntsync_cb = NAGOCheckBox("No ntsync")
        self._no_ntsync_cb.setChecked(_no_ntsync)
        self._no_ntsync_cb.setToolTip(
            "Sets PROTON_NO_NTSYNC=1 and PROTON_USE_NTSYNC=0 — disable ntsync.\n"
            "Two vars because GE-Proton versions genuinely disagree on which one\n"
            "they read (10-9 reads USE, 10-10+ reads NO; each ignores the other).\n\n"
            "No effect on Proton-CachyOS, which doesn't implement the toggle\n"
            "under either name.")

        for _w in (self._use_wayland_cb, self._use_wined3d_cb, self._use_wow64_cb,
                   self._use_gstreamer_cb, self._legacy_dx_cb, self._no_ntsync_cb,
                   self._no_esync_cb, self._no_fsync_cb, self._vn_jp_locale_cb):
            self._park_lay.addWidget(_w)

        # Tool UI Scale (DPI) — tools only. Wine LogPixels override applied
        # ONLY while this tool runs: set before launch, restored on exit
        # (see the launch bracket in _launch_game). 0 = off, registry untouched.
        # Exists because winecfg's "Screen resolution" (really DPI) is
        # prefix-wide — a shared prefix would leak the setting into games.
        self._tool_dpi_combo = NAGOComboBox()
        for _lbl, _dpi in (("96 (default)", 0), ("120 (125%)", 120),
                           ("144 (150%)", 144), ("168 (175%)", 168),
                           ("192 (200%)", 192)):
            self._tool_dpi_combo.addItem(_lbl, userData=_dpi)
        _cur_dpi = int(self.game.get("tool_dpi", 0) or 0) if self.game else 0
        _dpi_idx = self._tool_dpi_combo.findData(_cur_dpi)
        self._tool_dpi_combo.setCurrentIndex(_dpi_idx if _dpi_idx != -1 else 0)
        self._tool_dpi_combo.setToolTip(
            f"Wine DPI (LogPixels) applied only while this {_util} is running —\n"
            f"set at launch, restored when the {_util} exits. Games sharing this\n"
            f"prefix are unaffected. Fixes {_utils} whose UI renders too small.")
        self._park_lay.addWidget(self._tool_dpi_combo)

        # ── In-game upscaling (FSR4 / OptiScaler) — Proton/GOG ───────────
        # Detected upscaler line (filled by the off-thread FSR scan).
        self._fsr_detect_lbl = QLabel("")
        self._fsr_detect_lbl.setObjectName("fieldHint")
        self._fsr_detect_lbl.setVisible(False)

        _saved_fsr4 = (self.game.get("fsr4_upgrade", "") if self.game else "") or ""
        self._fsr4_cb = NAGOCheckBox("FSR4 Upgrade")
        self._fsr4_cb.setChecked(bool(_saved_fsr4))
        self._fsr4_cb.setToolTip(
            "Upgrades FSR 3.1+ games to FSR 4 (newest your Proton has).\n"
            "Pin a version: PROTON_FSR4_UPGRADE=4.0.0 in Env.\n"
            "Needs GE-Proton or Proton-CachyOS."
        )

        # No version list. It went stale with every FSR release (4.1.0 was
        # the newest offered while Proton had moved to 4.1.1, and current
        # Proton-CachyOS refuses most pinned versions). Saving "1"
        # (PROTON_FSR4_UPGRADE=1) lets Proton pick the newest DLL itself. A
        # pin still works from the entry's Env field, which overrides this
        # (Rule 12).

        _saved_opti = (self.game.get("optiscaler_dll", "") if self.game else "") or ""
        self._opti_cb = NAGOCheckBox("OptiScaler")
        self._opti_cb.setChecked(bool(_saved_opti))
        # Runner requirement corrected 02-09-2026. The old text said
        # "Requires Proton-CachyOS"; a grep across every installed build showed
        # PROTON_USE_OPTISCALER parsed by Proton-CachyOS (both variants) AND by
        # GE-Proton 11-6, whose utilities.py also passes PROTON_OPTISCALER_NAME
        # and WINE_OPTISCALER_NAME through. GE-Proton 10-14 and UMU-Proton have
        # no hits at all, so it is a version boundary within GE, not a distro.
        # NAGO's own OptiScaler (optiscaler.py), not Proton's: Proton's is
        # prefix-wide, so store launchers loaded it as well as the game.
        self._opti_cb.setToolTip(
            "Swaps the game's upscaler (DLSS/XeSS/FSR) for OptiScaler's.\n"
            "NAGO puts it next to the game's exe while the game runs and\n"
            "takes it out afterwards, so store launchers (Rockstar, EA,\n"
            "Ubisoft…) never load it. Works with any Proton.\n"
            "Install or update it in Settings → Tools. In-game: Insert opens\n"
            "its menu; your changes there are kept for this game.\n"
            "Combine with FSR4 Upgrade to use FSR 4 via OptiScaler."
        )

        # How OptiScaler gets loaded: under one of its DLL names (this
        # dropdown), or — "As ASI" on — as OptiScaler.asi through an ASI
        # loader whose file name the second dropdown picks.
        _opti_opt = parse_opti_setting(_saved_opti)
        self._opti_dll_combo = NAGOComboBox()
        self._opti_dll_combo.setObjectName("dlgCombo")
        for _dll in OPTISCALER_DLL_NAMES:
            self._opti_dll_combo.addItem(_dll, userData=_dll)
        # Shown (greyed) while As ASI is on; never picked by hand.
        self._opti_dll_combo.addItem("OptiScaler.asi", userData="asi")
        self._opti_dll_combo.setToolTip(
            "The file name OptiScaler goes in as. A game loads only some names —\n"
            "OptiScaler's wiki page for the game lists which work.")
        self._opti_last_dll = _opti_opt["dll"] or "dxgi.dll"
        _i = self._opti_dll_combo.findData("asi" if _opti_opt["method"] == "asi"
                                           else self._opti_last_dll)
        self._opti_dll_combo.setCurrentIndex(max(0, _i))

        self._opti_asi_cb = NAGOCheckBox("As ASI")
        self._opti_asi_cb.setChecked(_opti_opt["method"] == "asi")
        self._opti_asi_cb.setToolTip(
            "Load OptiScaler as OptiScaler.asi through an ASI loader — for\n"
            "games whose wiki page says the DLL names don't work.")
        self._opti_loader_combo = NAGOComboBox()
        self._opti_loader_combo.setObjectName("dlgCombo")
        self._opti_loader_combo.addItem("Auto", userData="auto")
        for _dll in ASI_LOADER_NAMES:
            self._opti_loader_combo.addItem(_dll, userData=_dll)
        _i = self._opti_loader_combo.findData(_opti_opt["loader"] or "auto")
        self._opti_loader_combo.setCurrentIndex(max(0, _i))
        self._opti_loader_combo.setToolTip(
            "The ASI loader's file name. Auto uses a loader the game folder\n"
            "already has (ScriptHook, a mod loader…), else puts NAGO's in\n"
            "under the first free name, dinput8.dll first.")

        def _asi_toggled(on):
            # The DLL dropdown shows OptiScaler.asi while As ASI is on and
            # gets its last name back when it goes off.
            if on:
                cur = self._opti_dll_combo.currentData()
                if cur and cur != "asi":
                    self._opti_last_dll = cur
                self._opti_dll_combo.setCurrentIndex(self._opti_dll_combo.findData("asi"))
            else:
                self._opti_dll_combo.setCurrentIndex(
                    max(0, self._opti_dll_combo.findData(self._opti_last_dll)))
            self._refresh_opti_dll_states()
        self._opti_asi_cb.toggled.connect(_asi_toggled)

        self._opti_patcher_cb = NAGOCheckBox("OptiPatcher")
        self._opti_patcher_cb.setChecked(bool(_opti_opt["patcher"]))
        self._opti_patcher_cb.setToolTip(
            "OptiScaler plugin: shows DLSS / frame-gen inputs in supported\n"
            "games without spoofing the GPU (faster, fewer crashes). Only\n"
            "for games on its support list; a game update can break it.")

        # The game's saved OptiScaler.ini — what the in-game menu changes.
        # Icon buttons beside the dropdown, so they cost no row of their own.
        self._opti_ini_edit_btn = QPushButton(" Edit ini")
        self._opti_ini_edit_btn.setIcon(ph_icon("note-pencil", 18))
        self._opti_ini_edit_btn.setObjectName("secondary")
        self._opti_ini_edit_btn.setFixedHeight(34)
        self._opti_ini_edit_btn.setToolTip(
            "Edit this game's OptiScaler.ini in your text editor.\n"
            "While the game runs this is the live copy OptiScaler reads.")
        self._opti_ini_edit_btn.clicked.connect(self._on_opti_ini_edit)
        self._opti_ini_reset_btn = QPushButton(" Reset")
        self._opti_ini_reset_btn.setIcon(ph_icon("arrows-counter-clockwise", 18))
        self._opti_ini_reset_btn.setObjectName("secondary")
        self._opti_ini_reset_btn.setFixedHeight(34)
        self._opti_ini_reset_btn.setToolTip(
            "Reset this game's OptiScaler settings — the next run starts\n"
            "from OptiScaler's defaults.")
        self._opti_ini_reset_btn.clicked.connect(self._on_opti_ini_reset)

        # Shadow warning — hidden unless _refresh_opti_dll_states() finds a
        # same-named DLL sitting next to the game exe. Word-wrapped: the path
        # is not shown but the message can still exceed one line at narrow
        # dialog widths.
        self._opti_warn_lbl = QLabel("")
        self._opti_warn_lbl.setObjectName("fieldHint")
        self._opti_warn_lbl.setWordWrap(True)
        self._opti_warn_lbl.setStyleSheet("color: #fbbf24;")
        self._opti_warn_lbl.setVisible(False)
        for _w in (self._fsr_detect_lbl, self._fsr4_cb, self._opti_cb,
                   self._opti_dll_combo, self._opti_asi_cb, self._opti_loader_combo,
                   self._opti_patcher_cb, self._opti_ini_edit_btn,
                   self._opti_ini_reset_btn, self._opti_warn_lbl):
            self._park_lay.addWidget(_w)

        # Upscaler line: scanned once on open, off the UI thread.
        if self.game and self.game.get("id"):
            QTimer.singleShot(0, self._run_fsr_scan)
        self._opti_cb.toggled.connect(self._refresh_opti_dll_states)
        self._opti_loader_combo.currentIndexChanged.connect(
            lambda _i: self._refresh_opti_dll_states())
        self._opti_dll_combo.currentIndexChanged.connect(
            lambda _i: self._refresh_opti_dll_states())
        self._opti_patcher_cb.toggled.connect(
            lambda _c: self._refresh_opti_dll_states())

        # Scan once on dialog open if FSR4 was already saved for this game.
        if self.game and self._fsr4_cb.isChecked():
            QTimer.singleShot(0, self._run_fsr_scan)
        # Availability greying + shadow check. Deferred like the FSR scan: both
        # read self.game/exe_path, and _on_type_change fires during Edit init
        # and would otherwise race this.
        if self.game:
            QTimer.singleShot(0, self._refresh_opti_dll_states)

        # ── rt-upscaler (not for Steam or tools) ──────────────────────────
        _upscale_enabled = bool(self.game.get("upscale_enabled", 0) if self.game else 0)
        self._upscale_cb = NAGOCheckBox("rt-upscaler")
        self._upscale_cb.setChecked(_upscale_enabled)
        self._upscale_cb.setToolTip(
            "Launches linux-rt-upscaler alongside this game.\n"
            "Requires 'upscale' command to be installed (pip install linux-rt-upscaler).\n"
            "For Proton/GOG games, PROTON_ENABLE_WAYLAND=0 is injected automatically.")
        # Not installed: off and greyed, the same as Gamescope / MangoHud — the
        # launch path skips it anyway (shutil.which("upscale")), so an "on"
        # switch would promise something that never runs. The saved choice is
        # stashed in _ups_missing_pref and written back on save, so opening the
        # dialog while it's uninstalled doesn't lose it.
        if not shutil.which("upscale"):
            self._ups_missing_pref = _upscale_enabled
            _upscale_enabled = False
            self._upscale_cb.setChecked(False)
            self._upscale_cb.setEnabled(False)
            self._upscale_cb.setToolTip(
                "rt-upscaler is not installed.\n"
                "Install via:  pipx install linux-rt-upscaler\n"
                "Then reopen this dialog.")

        # Exactly `upscale --help-all` (linux-rt-upscaler 1.1.x): models are
        # "ordered from lowest to highest quality", default fast; 'none' skips
        # the SRCNN model and uses only the scaler. No other claims — the
        # earlier "recommended" / "balanced" hints weren't from rt-upscaler.
        _UPSCALE_MODELS = [
            ("none",     "none — no AI model, scaler only"),
            ("veryfast", "veryfast — fastest, lowest quality"),
            ("faster",   "faster"),
            ("fast",     "fast — default"),
            ("3x12",     "3x12"),
            ("4x12",     "4x12"),
            ("4x16",     "4x16"),
            ("4x24",     "4x24"),
            ("4x32",     "4x32"),
            ("8x32",     "8x32 — highest quality, slowest"),
        ]
        self._upscale_model_combo = NAGOComboBox()
        self._upscale_model_combo.setObjectName("dlgCombo")
        # The closed combo would otherwise demand the width of its longest item
        # ("veryfast — fastest, lowest quality", 290px). NAGO's combo popup
        # sizes itself from its contents independently of the closed control,
        # so narrowing the box loses nothing — the full label is still readable
        # when open, and the selected text elides only in the narrowest case.
        self._upscale_model_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._upscale_model_combo.setMinimumContentsLength(12)
        for _mv, _ml in _UPSCALE_MODELS:
            self._upscale_model_combo.addItem(_ml, userData=_mv)
        _saved_model = (self.game.get("upscale_model", "fast") if self.game else "fast") or "fast"
        for _i in range(self._upscale_model_combo.count()):
            if self._upscale_model_combo.itemData(_i) == _saved_model:
                self._upscale_model_combo.setCurrentIndex(_i)
                break
        self._upscale_model_combo.setEnabled(_upscale_enabled)

        self._upscale_cb.toggled.connect(self._upscale_model_combo.setEnabled)

        # Crop — for games that draw a Win32 menu bar (or a status bar) inside
        # their window. Wine paints those into the same X window as the game,
        # so the upscaler captures and scales them too; --crop-* cuts them off
        # the captured frame. The upscaler maps mouse input through the crop
        # (confirmed on Rance 9), so clicks stay aligned. Pixels are measured
        # on the game window, per game, by trial; empty = 0.
        _crop_tip = (
            "Pixels cut off the game window before upscaling.\n"
            "Use it when a game shows a menu bar (System, Help…) or a\n"
            "status bar inside its window — the upscaler would scale it too.\n"
            "Find the value by trial; Wine's menu bar is usually about 20.\n"
            "Empty = no crop.")
        _saved_crop = _parse_upscale_crop(self.game.get("upscale_crop", "") if self.game else "")
        self._upscale_crop_edits = []
        for _side, _val in zip(("top", "bottom", "left", "right"), _saved_crop):
            _e = QLineEdit(str(_val) if _val else "")
            _e.setObjectName("dlgInput")
            _e.setPlaceholderText(_side)
            _e.setAlignment(Qt.AlignmentFlag.AlignCenter)
            # dlgInput's 12px side padding would elide "bottom" in a quarter
            # of the row, so these trim it to 4px. Padding is theme-neutral;
            # the app stylesheet still supplies colours and border.
            _e.setStyleSheet("padding-left: 4px; padding-right: 4px;")
            _e.setMinimumWidth(60)
            _e.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            _e.setValidator(QIntValidator(0, 9999, self))
            _e.setToolTip(f"Crop from the {_side} edge, in pixels.\n\n{_crop_tip}")
            _e.setEnabled(_upscale_enabled)
            self._upscale_cb.toggled.connect(_e.setEnabled)
            self._upscale_crop_edits.append(_e)
            self._park_lay.addWidget(_e)
        self._park_lay.addWidget(self._upscale_cb)
        self._park_lay.addWidget(self._upscale_model_combo)

        # Upscaling forces XWayland, so the Wayland toggle can't apply while it's on —
        # keep the UI honest by syncing the Wayland box whenever upscaling changes.
        self._upscale_cb.toggled.connect(lambda _=False: self._sync_upscale_conflicts())

        # ── comet — GOG only ──────────────────────────────────────────────
        # comet is the Galaxy Communication Service, so it is meaningless for
        # native/Proton/Steam entries and for Tools.
        self.use_comet_chk = NAGOCheckBox("Use Comet")
        self.use_comet_chk.setChecked(bool((self.game or {}).get("use_comet", 0)))
        self.use_comet_chk.setToolTip(
            "comet is an open-source replacement for GOG Galaxy's\n"
            "Communication Service. GOG games built on the Galaxy SDK expect\n"
            "that service to be listening locally; without it they fall back to\n"
            "LAN-only multiplayer and cannot record achievements.\n"
            "\n"
            "NAGO starts comet just before this game launches and it shuts\n"
            "itself down once the game exits.\n"
            "\n"
            "Enables: online lobbies (hosting and joining), achievements,\n"
            "statistics, leaderboards and friend presence.\n"
            "\n"
            "Requires comet and a GOG sign-in, both in Settings > Tools.\n"
            "If either is missing the game still\n"
            "launches — only the online features are unavailable.")
        self._park_lay.addWidget(self.use_comet_chk)

        # ── System Wine: disable the Proton-only toggles it can't honour ──────
        # Upscaling is never offered for a Tool, so it needs no handling here. HDR, FSR4, and
        # esync/fsync/ntsync are NOT tool-gated — they're ordinary Compatibility
        # toggles a Tool row carries the same as a game — so without this they'd
        # sit checkable-but-inert once Wine is picked (disable+tooltip was the
        # chosen treatment over hiding or leaving them silently active).
        # Original tooltips are saved once so re-selecting a real Proton build
        # restores them exactly, rather than leaving the Wine-explanation text
        # stuck on a control that's usable again.
        self._wine_gated_toggles = [
            (self._hdr_cb,       self._hdr_cb.toolTip()),
            (self._no_esync_cb,  self._no_esync_cb.toolTip()),
            (self._no_fsync_cb,  self._no_fsync_cb.toolTip()),
            (self._no_ntsync_cb, self._no_ntsync_cb.toolTip()),
            (self._fsr4_cb,      self._fsr4_cb.toolTip()),
        ]
        _WINE_TOOLTIP = ("Not available under System Wine — this only applies to "
                         "the Proton runtime.")

        def _sync_wine_toggle_state():
            _is_wine = self.proton_selector.selected_path() == SYSTEM_WINE_SENTINEL
            for _cb, _orig_tip in self._wine_gated_toggles:
                _cb.setEnabled(not _is_wine)
                _cb.setToolTip(_WINE_TOOLTIP if _is_wine else _orig_tip)
            # Edit nav: Proton page off under NW.js, Fixes off under System
            # Wine (see _v2_sync_nav) — re-run it on every change.
            getattr(self, "_v2_sync_nav", lambda: None)()

        self._sync_wine_toggle_state = _sync_wine_toggle_state
        self.proton_selector.combo.currentIndexChanged.connect(
            lambda _idx: self._sync_wine_toggle_state())
        # Run once now — an existing Tool already saved with Wine selected must
        # open with these correctly disabled, not just after the next change.
        self._sync_wine_toggle_state()

        # Banner + nav + pane. Built before the forced _on_type_change below so
        # its visibility pass sees the widgets in their final home.
        if self.game:
            self._build_edit_v2(layout, cur)
        else:
            self._build_add_v2(layout, cur)

        # Connect signal now — all widgets exist, no hasattr guards needed.
        # Then fire once to set the correct initial state.
        self.type_combo.currentIndexChanged.connect(self._on_type_change)
        self._on_type_change(idx_for_type)

        # ── Footer: Cancel / Save Game ─────────────────────────────────────
        footer_row = QHBoxLayout()
        # "Added on" label — Edit Game only, left-aligned, muted
        if self.game and self.game.get("added_at"):
            try:
                _added_dt = datetime.datetime.fromisoformat(self.game["added_at"])
                _added_str = _added_dt.strftime("%d %b %Y")
            except Exception:
                _added_str = self.game["added_at"]
            _added_lbl = QLabel(f"Added  {_added_str}")
            _added_lbl.setObjectName("fieldHint")
            footer_row.addWidget(_added_lbl)
        footer_row.addStretch()
        cancel_btn = QPushButton("  Cancel")
        cancel_btn.setIcon(ph_icon("x", 22))
        cancel_btn.setObjectName("secondary")
        cancel_btn.clicked.connect(self.reject)
        footer_row.addWidget(cancel_btn)
        # Button matches the dialog mode (same condition as the window title):
        # adding a new game vs saving changes to an existing one. "Save Game"
        # read like a savegame file — actively confusing in a launcher that
        # also manages ludusavi save backups.
        if self.game:
            save_btn = QPushButton("  Save Changes")
            save_btn.setIcon(ph_icon("floppy-disk", 22, "#ffffff"))
        else:
            save_btn = QPushButton(f"  Add {UTIL_NOUN}" if self._as_tool else "  Add Game")
            save_btn.setIcon(ph_icon("plus", 22, "#ffffff"))
        save_btn.setObjectName("primary")
        save_btn.setMinimumWidth(140)  # was fixed — "Save Changes" needs room to grow
        save_btn.clicked.connect(self._save)
        footer_row.addWidget(save_btn)
        layout.addLayout(footer_row)
        footer_row.setContentsMargins(20, 0, 20, 24)
        # The root layout runs at spacing 0 (banner flush with the body), and
        # a child layout with no spacing of its own inherits that — which
        # glued Cancel to Save. Pin the gap explicitly.
        footer_row.setSpacing(14)

    # ══ Add dialog layout (same frame as Edit: banner + nav + one card) ═════
    # The nav picks the RUNNER here (Native / Proton / Import) — clicking an
    # item drives the existing runner pills, so every handler (type_combo,
    # install mode, import auto-pick, name fill) runs exactly as before.
    _V2A_PILLS = {
        "native":     ("Native",     "#0d3320", "#6ee7b7", "#dcfce7", "#166534"),
        "proton":     ("Proton",     "#2a1f00", "#fbbf24", "#fef3c7", "#92400e"),
        "steam":      ("Steam",      "#0d2540", "#7dd3fc", "#e0f2fe", "#0369a1"),
        "heroic":     ("Heroic",     "#1e0d4a", "#c084fc", "#f3e8ff", "#7e22ce"),
        "lutris":     ("Lutris",     "#3a2200", "#ffaa22", "#fff7ed", "#c2410c"),
        "minigalaxy": ("Minigalaxy", "#1e0d4a", "#c084fc", "#f3e8ff", "#7e22ce"),
    }

    def _build_add_v2(self, layout, cur: str):
        self._add_v2 = True
        is_tool = self._entity == "tool"

        # ── Banner: placeholder art until a cover/hero is picked ────────────
        self._banner = _HeroBanner()
        layout.addWidget(self._banner)
        self._name_align = Qt.AlignmentFlag.AlignLeft
        self._v2_take(self.name_input)
        # placeholder-text-color here, not setPalette: the app QSS sets the
        # placeholder colour on polish and would override a palette tweak.
        self.name_input.setStyleSheet(
            "QTextEdit#dlgNameInput { font-size: 20px; font-weight: 700; color: #ffffff;"
            " background: transparent; border: none;"
            " selection-background-color: #3b5f8a;"
            " placeholder-text-color: rgba(255,255,255,0.45); }")
        self.name_input._ph_align = Qt.AlignmentFlag.AlignLeft
        self.name_input.setPlaceholderText(f"New {UTIL_NOUN}" if is_tool else "New Game")
        _nf = QFont(self.name_input.font())
        _nf.setPixelSize(20)
        _nf.setBold(True)
        self.name_input.setFont(_nf)
        self.name_input.setLineWrapMode(QTextEdit.LineWrapMode.NoWrap)
        self.name_input.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.name_input.setFixedHeight(QFontMetrics(_nf).lineSpacing() + 6)
        self._apply_name_align()
        self._banner.info_v.addWidget(self.name_input)
        self._v2a_name_hint = QLabel("Fills in from the executable you pick")
        self._v2a_name_hint.setStyleSheet("color: #c4c4cc; font-size: 12px; background: transparent;")
        self._banner.info_v.addWidget(self._v2a_name_hint)
        self.name_input.textChanged.connect(
            lambda: self._v2a_name_hint.setVisible(not self.name_input.toPlainText().strip()))
        self._v2a_name_hint.setVisible(not self.name_input.toPlainText().strip())
        # Runner pill (+ NW.js pill) top-left, same strip as Edit.
        self._v2a_pill = QLabel()
        self._v2a_pill.setFixedHeight(24)
        self._v2a_pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._banner.top_h.addWidget(self._v2a_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        self._v2_take(self._nwjs_pill)
        self._nwjs_pill.setFixedHeight(24)
        self._nwjs_pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._banner.top_h.addWidget(self._nwjs_pill, 0, Qt.AlignmentFlag.AlignVCenter)
        self._banner.top_h.addStretch(1)
        self._banner.cover_btn.clicked.connect(self._open_art_picker)
        self._banner.hero_btn.clicked.connect(self._open_hero_picker)
        self._banner.icon_btn.clicked.connect(self._open_icon_picker)
        self._banner.hero_btn.hide()
        self._banner.icon_btn.hide()
        self._pending_hero_path = ""
        self._pending_icon_path = ""
        self._iw = None
        self._hw = None
        self._auto_hw = None
        self._v2_refresh_banner()

        # ── Body: runner bar + pane (same frame as Edit) ────────────────────
        body = QWidget()
        bh = QVBoxLayout(body)
        bh.setContentsMargins(20, 12, 20, 14)
        bh.setSpacing(12)
        nav, nv = _v2_segbar()
        pane = QFrame()
        pane.setObjectName("settingsSection")
        pane.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        pv = QVBoxLayout(pane)
        pv.setContentsMargins(12, 10, 12, 10)
        pv.setSpacing(0)
        sa = QScrollArea()
        sa.setWidgetResizable(True)
        sa.setFrameShape(QFrame.Shape.NoFrame)
        sa.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        sa.setObjectName("v2Scroll")
        page = QWidget()
        page.setObjectName("v2Page")
        page.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        v = QVBoxLayout(page)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(12)
        v.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        sa.setWidget(page)
        sa.setStyleSheet("QScrollArea#v2Scroll, QWidget#qt_scrollarea_viewport,"
                         " QWidget#v2Page { background: transparent; border: none; }")
        pv.addWidget(sa)
        bh.addWidget(nav, 0)
        bh.addWidget(pane, 1)
        layout.addWidget(body, 1)

        # Nav = the runner pills. Tools are Proton-only: one item.
        self._v2a_nav = {}
        _items = ([("proton", "cpu", UTIL_NOUN, f"Windows {_util}")] if is_tool else
                  [("native", "app-window", "Native", "Linux game"),
                   ("proton", "cpu", "Proton", "Windows game"),
                   ("import", "stack", "Import",
                    " · ".join(b.text().strip() for b in self._import_src_btns if b.isEnabled())
                    or "No launchers found")])
        _btn_for = {b.property("runnerValue"): b for b in self._runner_btns}
        for _key, _ic, _lb, _st in _items:
            it = _SegTab(_ic, _lb)
            it.setStatus(_st)
            _b = _btn_for.get(_key)
            if _b is not None and not _b.isEnabled():
                it.setEnabled(False)
                it.setToolTip(_b.toolTip())
            it.clicked.connect(lambda _=False, k=_key: self._v2a_go(k))
            nv.addWidget(it, 1)
            self._v2a_nav[_key] = it
        # A one-tab bar is a control that does nothing — Add Tool skips it.
        nav.setVisible(not is_tool)

        # Heading row: title + (Proton) Installed / Run installer switch.
        # Fixed-height row so the card's content doesn't jump when the
        # Installed / Run installer switch comes and goes with the runner.
        _hrw = QWidget()
        _hrw.setFixedHeight(32)
        _hr = QHBoxLayout(_hrw)
        _hr.setContentsMargins(0, 0, 0, 0)
        self._v2a_heading = self._v2_sub("")
        _hr.addWidget(self._v2a_heading)
        _hr.addStretch(1)
        # NAGO's choice bar, 32 tall to fit this fixed-height heading row.
        _modes = ("browse", "install")
        self._v2a_mode = NAGOChoiceBar(("Installed", "Run installer"), height=24)
        self._v2a_mode.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._v2a_mode.setFixedWidth(220)
        self._v2a_mode.changed.connect(lambda k, ms=_modes: (self._on_proton_mode_picked(ms[k]),
                                                              self._v2a_sync()))
        _hr.addWidget(self._v2a_mode)
        self._v2a_count = QLabel("")
        self._v2a_count.setObjectName("fieldHint")
        _hr.addWidget(self._v2a_count)
        v.addWidget(_hrw)

        # Files (Native / Proton / Tool): the existing exe page, as is.
        self._v2a_files = QWidget()
        _fv = QVBoxLayout(self._v2a_files)
        _fv.setContentsMargins(0, 0, 0, 0)
        _fv.setSpacing(12)
        # The whole row-2 stack, not its exe page: Import's source buttons
        # switch this stack's page by index, so its pages must stay in it.
        # While a Native/Proton runner is active it sits on the exe page; on
        # Import this box is hidden and the list below replaces the combos.
        _fv.addWidget(self._v2_take(self._row2_stack))
        _fv.addWidget(self._v2_take(self._inst_options_row))
        if is_tool:
            _fv.addWidget(self._v2_field("UI scale", self._tool_dpi_combo))
        # Found / not-found hint belongs right under the exe's Browse row.
        self._exe_card_layout.insertWidget(3, self._v2_take(self.exe_hint))
        _fv.addWidget(self._v2_take(self._use_nwjs_cb))
        self._use_nwjs_cb.setSwitch("Runs RPG Maker MV/MZ without Wine", label="NW.js runtime")
        _fv.addWidget(self._v2_take(self._store_hint_widget))
        v.addWidget(self._v2a_files)

        # Import: source chips + search + installed-games list.
        self._v2a_import = QWidget()
        _iv = QVBoxLayout(self._v2a_import)
        _iv.setContentsMargins(0, 0, 0, 0)
        _iv.setSpacing(12)
        _ch = QHBoxLayout()
        _ch.setContentsMargins(0, 0, 0, 0)
        _ch.setSpacing(6)
        # Only launchers that were actually found get a button; they share
        # the row evenly. Icons stay while they fit (up to three buttons) —
        # with all four, "Minigalaxy" plus its icon can't fit a quarter of
        # the card, so the row goes text-only rather than clipping.
        # Shown as NAGO's choice bar; the old buttons stay (hidden) as the
        # state the rest of the dialog reads, and the bar clicks them.
        _found = [b for b in self._import_src_btns if b.isEnabled()]
        for _sb in self._import_src_btns:
            self._v2_take(_sb)
            _sb.setParent(self._v2a_import)
            _sb.hide()
            if _sb.isEnabled():
                _sb.clicked.connect(lambda _=False: self._v2a_after_source())
        if _found:
            _icons = None if len(_found) >= 4 else [b.icon() for b in _found]
            self._v2a_src_bar = NAGOChoiceBar(
                [b.text().strip() for b in _found],
                next((i for i, b in enumerate(_found) if b.isChecked()), -1),
                height=30, icons=_icons)
            self._v2a_src_bar.changed.connect(lambda k, f=_found: f[k].click())
            for _i, _sb in enumerate(_found):
                _sb.toggled.connect(lambda on, i=_i: on and self._v2a_src_bar.setCurrent(i))
            _ch.addWidget(self._v2a_src_bar, 1)
        _iv.addLayout(_ch)
        self._v2a_search = QLineEdit()
        self._v2a_search.setObjectName("dlgInput")
        self._v2a_search.setPlaceholderText("Search installed games")
        self._v2a_search.setClearButtonEnabled(True)
        self._v2a_search.textChanged.connect(self._v2a_filter)
        _iv.addWidget(self._v2a_search)
        self._v2a_list = QListWidget()
        self._v2a_list.setItemDelegate(_ImportListDelegate(self._v2a_list))
        self._v2a_list.setUniformItemSizes(True)
        self._v2a_list.setMinimumHeight(150)
        self._v2a_list.currentRowChanged.connect(self._v2a_pick_row)
        _iv.addWidget(self._v2a_list, 1)
        # Large stretch: when Import is showing, the list takes the card's
        # spare height instead of sharing it with the trailing stretch.
        v.addWidget(self._v2a_import, 100)

        # Proton version — Proton runner, tools, and GOG-store imports.
        self._v2a_proton = QWidget()
        _pv2 = QVBoxLayout(self._v2a_proton)
        _pv2.setContentsMargins(0, 0, 0, 0)
        _pv2.setSpacing(12)
        _pv2.addWidget(self._v2_sep())
        _pv2.addWidget(self._v2_field("Proton/Wine" if is_tool else "Proton",
                                      self.proton_selector))
        # Add keeps the common case to one combo: the found-count hint was
        # hidden here before (it sat in the custom-path row), and stays so.
        if self.proton_selector.hint_lbl is not None:
            self.proton_selector.hint_lbl.hide()
        v.addWidget(self._v2a_proton)
        v.addStretch(1)

        # The runner can change WITHOUT the nav: browsing a Windows .exe under
        # Native flips to Proton (and a Linux file back), and an exe inside a
        # Steam library hands over to the Steam importer. So the nav reads the
        # pills' state instead of remembering its own, and every pill / source
        # / type change re-syncs it — deferred one tick so the handler that
        # caused it has finished filling the combos first.
        _later = lambda *_a: QTimer.singleShot(0, self._v2a_sync)
        self.type_combo.currentIndexChanged.connect(_later)
        for _b in self._runner_btns:
            _b.toggled.connect(_later)
        for _sb in self._import_src_btns:
            _sb.toggled.connect(_later)
        self._v2a_list_src = None
        self._v2a_sync()

    def _v2a_go(self, key: str):
        """Nav click → the matching runner pill (exactly as clicking it did)."""
        it = self._v2a_nav.get(key)
        if it is None or not it.isEnabled():
            return
        _b = next((b for b in self._runner_btns if b.property("runnerValue") == key), None)
        if _b is not None and not _b.isChecked():
            _b.click()
        self._v2a_sync()

    def _v2a_source(self) -> str:
        for b in getattr(self, "_import_src_btns", []):
            if b.isChecked():
                return b.text().strip().lower()
        return ""

    def _v2a_sync(self):
        if not getattr(self, "_add_v2", False):
            return
        is_tool = self._entity == "tool"
        run = next((b.property("runnerValue") for b in self._runner_btns
                    if b.isChecked()), "proton")
        if is_tool or run not in ("native", "proton", "import"):
            run = "proton"
        # Import shown with a different source than the list was built from
        # (a programmatic pick, e.g. the Steam-library takeover) → rebuild.
        if run == "import" and self._v2a_source() != getattr(self, "_v2a_list_src", None):
            self._v2a_after_source()
            return
        for k, it in self._v2a_nav.items():
            it.setActive(k == run)
        self._v2a_heading.setText({"native": "LINUX GAME", "import": "INSTALLED GAMES"}.get(
            run, f"WINDOWS {UTIL_NOUN.upper()}" if is_tool else "WINDOWS GAME"))
        self._v2a_mode.setVisible(run == "proton")
        _mode = getattr(self, "_proton_install_mode", "browse")
        self._v2a_mode.setCurrent(1 if _mode == "install" else 0)
        self._v2a_files.setVisible(run in ("native", "proton"))
        self._v2a_import.setVisible(run == "import")
        self._v2a_count.setVisible(run == "import")
        kind = self.type_combo.currentData()
        self._v2a_proton.setVisible(run == "proton" or (run == "import" and kind == "gog"))
        _key = self._v2a_source() if run == "import" else run
        _p = self._V2A_PILLS.get(_key) or self._V2A_PILLS["proton"]
        lt = _current_theme() == "light"
        self._v2a_pill.setText(_p[0])
        self._v2a_pill.setStyleSheet(
            f"color: {_p[4] if lt else _p[2]}; background: {_p[3] if lt else _p[1]};"
            " border-radius: 5px; padding: 2px 9px; font-size: 11px; font-weight: 700;")
        self._v2a_pill.setVisible(bool(_key))

    def _v2a_after_source(self):
        """Rebuild the list from whichever combo the picked source filled."""
        src = self._v2a_source()
        self._v2a_list_src = src
        lst = self._v2a_list
        lst.blockSignals(True)
        lst.clear()
        in_lib_appids, in_lib_exes, in_lib_dirs = set(), set(), set()
        try:
            _c = db_con()
            for _gt, _ex, _dir in _c.execute("SELECT game_type, exe_path, install_dir FROM games"):
                if _gt == "steam":
                    in_lib_appids.add(str(_ex or ""))
                else:
                    if _ex:
                        in_lib_exes.add(str(_ex))
                    if _dir:
                        in_lib_dirs.add(str(_dir).rstrip("/"))
            _c.close()
        except Exception:
            pass
        combo = self.steam_combo if src == "steam" else self.gog_combo
        n_ok = 0
        first_ok = -1
        cur_row = -1          # row of the game the combo already points at
        for i in range(combo.count()):
            data = combo.itemData(i)
            text = combo.itemText(i)
            name, _, hint = text.partition("  —  ")
            if src == "steam":
                if not data:
                    continue
                in_lib = str(data) in in_lib_appids
            else:
                if not isinstance(data, dict) or not data:
                    continue
                _exe = data.get("exe_path") or ""
                # Installed only: an entry whose files are gone can't import.
                if _exe and not Path(_exe).exists():
                    continue
                # Minigalaxy records no exe, only the folder — match on that.
                _dir = str(data.get("install_dir") or data.get("install_path") or "").rstrip("/")
                in_lib = ((bool(_exe) and _exe in in_lib_exes)
                          or (not _exe and bool(_dir) and _dir in in_lib_dirs))
            it = QListWidgetItem(name.strip())
            it.setData(Qt.ItemDataRole.UserRole, i)
            it.setData(Qt.ItemDataRole.UserRole + 1, "In library" if in_lib else hint.strip())
            if in_lib:
                it.setFlags(Qt.ItemFlag.NoItemFlags)
                it.setForeground(QColor(_t("#5a5a62", "#a1a1aa")))
            else:
                n_ok += 1
                if first_ok < 0:
                    first_ok = lst.count()
                if i == combo.currentIndex():
                    cur_row = lst.count()
            lst.addItem(it)
        lst.blockSignals(False)
        self._v2a_count.setText(f"{n_ok} game{'s' if n_ok != 1 else ''} to import"
                                if src else "")
        if first_ok < 0 and self.name_input.toPlainText().strip() == self._name_auto:
            # Nothing importable — don't leave an already-added game's name
            # in the field from the source's automatic first pick.
            self.name_input.setPlainText("")
        if lst.count() == 0:
            _e = QListWidgetItem(f"No installed {src.capitalize() or ''} games found".replace("  ", " "))
            _e.setFlags(Qt.ItemFlag.NoItemFlags)
            lst.addItem(_e)
        elif cur_row >= 0:
            # Keep the combo's current game (e.g. the Steam-library takeover
            # already picked the game whose exe you browsed) — just show it.
            lst.blockSignals(True)
            lst.setCurrentRow(cur_row)
            lst.blockSignals(False)
            lst.scrollToItem(lst.item(cur_row))
        elif first_ok >= 0:
            lst.setCurrentRow(first_ok)
        self._v2a_filter(self._v2a_search.text())
        self._v2a_sync()

    def _v2a_filter(self, text: str):
        q = (text or "").strip().lower()
        for r in range(self._v2a_list.count()):
            it = self._v2a_list.item(r)
            it.setHidden(bool(q) and q not in it.text().lower())

    def _v2a_pick_row(self, row: int):
        it = self._v2a_list.item(row) if row >= 0 else None
        if it is None or it.data(Qt.ItemDataRole.UserRole) is None:
            return
        idx = int(it.data(Qt.ItemDataRole.UserRole))
        combo = self.steam_combo if self._v2a_source() == "steam" else self.gog_combo
        if combo.currentIndex() != idx:
            combo.setCurrentIndex(idx)     # existing handler fills the name
        else:
            # Same index already selected — re-run the pick so the name follows.
            (self._on_steam_game_picked if combo is self.steam_combo
             else self._on_gog_game_picked)(idx)

    # ══ Edit dialog layout (hero banner + section bar + one pane) ═══════════
    # Every control is built once in _build (same attribute, same handlers,
    # same save path); this takes the ones each section shows into its page.
    _hero_tried: "set" = set()   # game ids already auto-fetched this session

    @staticmethod
    def _v2_take(w):
        """Detach w from whatever layout holds it (no 'already in a layout'
        warning when it is added to its new page)."""
        par = w.parentWidget()
        lay = par.layout() if par is not None else None

        def _rm(l):
            for i in range(l.count()):
                it = l.itemAt(i)
                if it is None:
                    continue
                if it.widget() is w:
                    l.takeAt(i)
                    return True
                sub = it.layout()
                if sub is not None and _rm(sub):
                    return True
            return False
        if lay is not None:
            _rm(lay)
        return w


    @staticmethod
    def _v2_sub(text: str) -> QLabel:
        l = QLabel(text.upper())
        l.setObjectName("sectionLabel")
        return l

    @staticmethod
    def _v2_sep() -> QFrame:
        f = _HairLine()
        f.setFrameShape(QFrame.Shape.HLine)
        f.setObjectName("dialogSepFlush")
        f.setFixedHeight(1)
        return f

    # ── Shader cache row (Game tab) ──
    def _build_shader_cache_row(self) -> QWidget:
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(8)
        # Button left, like Browse… / Open folder above it; the size after it
        # in body text so it reads at a glance.
        self._sc_btn = QPushButton("Clear cache")
        self._sc_btn.setObjectName("secondary")
        _tight_btn(self._sc_btn, 32)
        self._sc_btn.setEnabled(False)
        self._sc_btn.clicked.connect(self._clear_shader_cache)
        h.addWidget(self._sc_btn)
        self._sc_lbl = QLabel("Measuring…")
        self._sc_lbl.setStyleSheet(f"color: {_t('#d4d4d8', '#3f3f46')}; font-size: 14px; "
                                   "background: transparent;")
        h.addSpacing(4)
        h.addWidget(self._sc_lbl, 1)
        # Hovering the size (or the row around it) shows where the cache lives.
        _where = str(_game_shader_cache_dir(self.game.get("id")))
        self._sc_lbl.setToolTip(_where)
        w.setToolTip(_where)
        self._sc_size_ready.connect(self._on_sc_size)
        self._measure_shader_cache()
        return w

    def _game_running_here(self) -> bool:
        lib = getattr(self.parent(), "library_page", None)
        gid = self.game.get("id")
        return bool(lib is not None and gid is not None and (
            gid in getattr(lib, "_running_games", {}) or gid in getattr(lib, "_launching_games", set())))

    def _measure_shader_cache(self):
        d = _game_shader_cache_dir(self.game.get("id"))

        def run():
            total = -1
            try:
                if d.is_dir():
                    total = 0
                    for root, _dirs, files in os.walk(d):
                        for f in files:
                            try:
                                total += os.lstat(os.path.join(root, f)).st_size
                            except OSError:
                                pass
            except OSError:
                total = -1
            try:
                self._sc_size_ready.emit(total)
            except RuntimeError:
                pass        # dialog closed meanwhile
        threading.Thread(target=run, name="nago-sc-size", daemon=True).start()

    def _on_sc_size(self, total: int):
        try:
            if total <= 0:
                self._sc_lbl.setText("Empty · built as the game runs")
                self._sc_btn.setEnabled(False)
                self._sc_btn.setToolTip("")
                return
            self._sc_lbl.setText(_human_size(total))
            running = self._game_running_here()
            self._sc_btn.setEnabled(not running)
            self._sc_btn.setToolTip("Close the game first." if running else
                                    "Shaders compile again on the next launch.")
        except RuntimeError:
            pass

    def _clear_shader_cache(self):
        if self._game_running_here():
            return
        d = _game_shader_cache_dir(self.game.get("id"))
        try:
            shutil.rmtree(d)
        except FileNotFoundError:
            pass
        except OSError as e:
            self._sc_lbl.setText(f"Couldn't clear it: {e.strerror or e}")
            return
        _NAGOLog.session(f"[shader cache] cleared for {self.game.get('name', '')}: {d}")
        self._sc_lbl.setText("Cleared · rebuilt on the next launch")
        self._sc_btn.setEnabled(False)
        self._sc_btn.setToolTip("")

    def _dx_hint_label(self, is_tool: bool) -> "QLabel | None":
        """"Game uses: DirectX 12 | Vulkan" — every graphics API the running
        game was seen rendering with (LibraryPage._dx_arm), in grey, with the
        one from its last session in colour. None when there's nothing to
        show: tools, native games, nothing seen yet, or a list built by older
        detection rules (it starts over on the next run)."""
        import html
        g = self.game or {}
        seen = [k for k in (g.get("dx_seen") or "").split(",") if k]
        if (is_tool or not seen or
                (g.get("game_type") or "").lower() not in ("proton", "gog", "steam")):
            return None
        if (g.get("dx_key") or "").split(":")[0] != _DX_RULES:
            return None
        # A list from before dx_last existed is one session's answer — so it
        # IS the last one.
        last = {k for k in (g.get("dx_last") or "").split(",") if k} or set(seen)
        # The last-used API keeps its own colour: every DirectX one light
        # blue, Vulkan its Khronos red (#a41e22 on light; lifted on dark so it
        # stays readable), OpenGL orange. "OpenGL or Vulkan" is neutral —
        # it's undecided. The rest are the label grey.
        _dx = _t("#38bdf8", "#0369a1")
        colour = {k: _dx for k in ("dx12", "dx11", "dx10", "dx9", "dx8",
                                   "d3d7", "dd2d", "dx7")}
        colour.update({"vk":   _t("#f0565b", "#a41e22"),
                       "gl":   _t("#fb923c", "#c2410c"),
                       "glvk": _t("#d4d4d8", "#3f3f46")})
        _grey = _t("#71717a", "#a1a1aa")
        sep = f'<span style="color:{_t("#52525b", "#a1a1aa")};"> | </span>'
        head = f'<span style="color:{_grey};">Game uses:&nbsp;&nbsp;</span>'
        body = sep.join(
            f'<span style="color:{colour[k] if k in last else _grey};">{html.escape(n)}</span>'
            for k, n in _DX_APIS if k in seen)
        if not body:
            return None
        lbl = QLabel()
        lbl.setObjectName("fieldHint")
        lbl.setTextFormat(Qt.TextFormat.RichText)
        lbl.setStyleSheet("font-size: 13px;")       # same as "Game supports:"
        lbl.setWordWrap(True)
        lbl.setText(head + body)
        if "dx7" in seen:
            tip = ("2D DirectDraw or Direct3D 3–7. Run once with Legacy DirectX "
                   "on to tell which.")
        elif "dd2d" in seen:
            tip = "Legacy DirectX doesn't help 2D games."
        else:
            tip = "Seen while the game ran. In colour: the last run."
        lbl.setToolTip(tip)
        return lbl

    def _v2_dll_hint(self, env_input: QLineEdit, folders, opti=lambda: "") -> QWidget:
        """One line under an Environment variables field, for Wine entries:
        mod-loader DLLs in the game folder that WINEDLLOVERRIDES doesn't list
        yet (+ Add overrides, which writes them into the field as n,b), or a
        WINEDLLOVERRIDES group Wine would ignore. Hidden otherwise. `folders`
        is called again whenever the exe changes.

        `opti` returns OptiScaler's injection name (no ".dll") while it's on,
        else "". That name is never offered: NAGO puts OptiScaler in the game
        folder under it at launch, and won't replace a game's own file of
        that name — the line says so instead."""
        row = QWidget()
        h = QHBoxLayout(row)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(12)
        lbl = QLabel("")
        lbl.setObjectName("fieldHint")
        lbl.setWordWrap(True)
        h.addWidget(lbl, 1)
        btn = QPushButton("Add overrides")
        btn.setObjectName("secondary")
        _tight_btn(btn, 32)
        btn.setToolTip("Adds them to WINEDLLOVERRIDES as n,b — the game folder's\n"
                       "copy first, Wine's own if that fails.")
        h.addWidget(btn, 0, Qt.AlignmentFlag.AlignVCenter)
        st = {"found": find_proxy_dlls(folders()), "missing": []}
        _warn = _t("#fbbf24", "#b45309")
        _hint = _t("#71717a", "#a1a1aa")

        def _sync(*_a):
            from .library_page import LibraryPage  # late import: library_page imports this module
            val = LibraryPage._parse_env_vars(env_input.text()).get("WINEDLLOVERRIDES", "")
            covered, problems = parse_dll_overrides(val)
            _op = (opti() or "").lower()
            clash = _op if _op in st["found"] else ""
            st["missing"] = [d for d in st["found"] if d not in covered and d != _op]
            _has = ("Game folder has " + ", ".join(f"{d}.dll" for d in st["missing"])
                    if st["missing"] else "")
            if problems:
                lbl.setStyleSheet(f"color: {_warn};")
                lbl.setText(f"WINEDLLOVERRIDES: Wine ignores “{problems[0]}” — "
                            "a mode is n, b, n,b, b,n or empty")
            elif clash:
                lbl.setStyleSheet(f"color: {_warn};")
                lbl.setText(f"{clash}.dll is already in the game folder, so OptiScaler is skipped"
                            + (" · also has " + ", ".join(f"{d}.dll" for d in st["missing"])
                               if st["missing"] else ""))
            elif _has:
                lbl.setStyleSheet(f"color: {_hint};")
                lbl.setText(_has)
            row.setVisible(bool(problems or clash or st["missing"]))
            btn.setVisible(bool(st["missing"]))

        def _add():
            if st["missing"]:
                env_input.setText(add_dll_overrides(env_input.text(), st["missing"]))

        def _rescan(*_a):
            st["found"] = find_proxy_dlls(folders())
            _sync()

        btn.clicked.connect(_add)
        env_input.textChanged.connect(lambda _t: _sync())
        row._rescan = _rescan
        row._sync = _sync
        _sync()
        return row

    def _v2_field(self, label: str, widget, right: "QWidget | None" = None) -> QWidget:
        box = QWidget()
        v = QVBoxLayout(box)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(6)
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        lbl = QLabel(label)
        lbl.setObjectName("fieldHintSm")
        head.addWidget(lbl)
        head.addStretch(1)
        if right is not None:
            head.addWidget(right)
        v.addLayout(head)
        v.addWidget(self._v2_take(widget))
        return box

    # Width of every switch-row dropdown on the Display tab. 180 so the
    # MangoHud switch ("Performance overlay", 172 px) fits above its FPS cap
    # in the same column, with a few px to spare for font differences.
    _V2_COMBO_W = 180

    def _v2_row(self, cb, combo) -> QWidget:
        """Switch on the left, its value combo on the right."""
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(12)
        h.addWidget(self._v2_take(cb), 1)
        self._v2_take(combo)
        combo.setFixedWidth(self._V2_COMBO_W)
        combo.setFixedHeight(34)
        h.addWidget(combo, 0, Qt.AlignmentFlag.AlignVCenter)
        return w

    def _v2_solo(self, cb) -> QWidget:
        """A switch row with no dropdown. Not height-pinned: the switch with
        its two text lines is 36 px, taller than a dropdown (34), and a fixed
        34 clipped the bottom of "Swaps FSR 3.1 for FSR 4". Left free, it is
        exactly as tall as a _v2_row (that row is also as tall as its switch)."""
        w = QWidget()
        w.setMinimumHeight(34)      # same rhythm as a _v2_row now switches are one line
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(0)
        h.addWidget(self._v2_take(cb), 0, Qt.AlignmentFlag.AlignVCenter)
        h.addStretch(1)
        return w

    @staticmethod
    def _v2_page():
        pg = QWidget()
        v = QVBoxLayout(pg)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(12)
        return pg, v

    def _build_edit_v2(self, layout, cur: str):
        self._edit_v2 = True
        is_tool  = self._entity == "tool"
        is_steam = cur == "steam"
        is_pg    = cur in ("proton", "gog")

        self._banner = _HeroBanner()
        layout.addWidget(self._banner)

        # Name — same QTextEdit every caller already reads, restyled for the art.
        self._name_align = Qt.AlignmentFlag.AlignLeft
        self._v2_take(self.name_input)
        self.name_input.setStyleSheet(
            "QTextEdit#dlgNameInput { font-size: 20px; font-weight: 700; color: #ffffff;"
            " background: transparent; border: none;"
            " selection-background-color: #3b5f8a; }")
        self.name_input._ph_align = Qt.AlignmentFlag.AlignLeft
        _nf = QFont(self.name_input.font())
        _nf.setPixelSize(20)
        _nf.setBold(True)
        self.name_input.setFont(_nf)
        self.name_input.setLineWrapMode(QTextEdit.LineWrapMode.NoWrap)
        self.name_input.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.name_input.setFixedHeight(QFontMetrics(_nf).lineSpacing() + 6)
        self._apply_name_align()
        self._banner.info_v.addWidget(self.name_input)

        _srow = self._v2_take(self._stats_row)
        _srow.layout().setSpacing(20)
        for _sw in _srow.findChildren(QFrame, "statWidget"):
            _sw.layout().setContentsMargins(0, 0, 0, 0)
            _sw.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        _srow.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        _bottom = QHBoxLayout()
        _bottom.setContentsMargins(0, 0, 0, 2)
        _bottom.setSpacing(12)
        _bottom.addWidget(_srow, 0, Qt.AlignmentFlag.AlignBottom)
        _bottom.addStretch(1)
        # Rating — where the runner badge used to sit. Follows Settings ▸
        # Show rating exactly like the library cards: off means "I don't use
        # ratings", so there is no control at all. Staged like playtime: only
        # Save Changes writes it; Cancel discards.
        self._rating_staged = 0.0
        try:
            _rc = db_con()
            _rr = _rc.execute("SELECT rating FROM games WHERE id=?",
                              (self.game.get("id"),)).fetchone()
            _rc.close()
            self._rating_staged = float((_rr[0] if _rr else 0) or 0)
        except Exception:
            self._rating_staged = float(self.game.get("rating") or 0)
        self._rating_dirty = False
        self._v2_stars = StarRating(self._rating_staged, star_px=20)
        self._v2_stars.empty_color = "#8a8a94"

        def _on_v2_rating(v):
            self._rating_staged = float(v)
            self._rating_dirty = True
        self._v2_stars.rating_changed.connect(_on_v2_rating)
        self._v2_stars.setVisible(bool(self.config.get("show_rating", True)))
        _bottom.addWidget(self._v2_stars, 0, Qt.AlignmentFlag.AlignBottom)
        self._banner.info_v.addLayout(_bottom)

        # Top-left: runner badge (+ NW.js) | categories.
        _top = self._banner.top_h
        _top.addWidget(self._v2_take(self._runner_badge_box), 0, Qt.AlignmentFlag.AlignVCenter)
        _cats = []
        if self.game.get("id"):
            try:
                _cids = db_get_game_categories(self.game["id"])
                _all = {c["id"]: c["name"] for c in db_get_categories()} if _cids else {}
                _cats = [_all[c] for c in _cids[:7] if _all.get(c)]
            except Exception:
                _cats = []
        if _cats:
            _bar = QFrame()
            _bar.setFixedSize(1, 16)
            _bar.setStyleSheet("background: rgba(255,255,255,0.45); border: none;")
            _top.addWidget(_bar, 0, Qt.AlignmentFlag.AlignVCenter)
            _top.addWidget(CategoryPillStrip(_cats), 1, Qt.AlignmentFlag.AlignVCenter)
        else:
            _top.addStretch(1)
        self._banner.info.setStyleSheet(
            "QWidget#heroInfo QFrame#statWidget { background: transparent; border: none; }"
            "QWidget#heroInfo QLabel#statLabel { color: #c4c4cc; font-size: 10px;"
            " letter-spacing: 0.6px; background: transparent; }"
            "QWidget#heroInfo QLabel#statValue { color: #ffffff; font-size: 13px;"
            " font-weight: 600; background: transparent; }")
        self._banner.cover_btn.clicked.connect(self._open_art_picker)
        self._banner.hero_btn.clicked.connect(self._open_hero_picker)
        self._banner.icon_btn.clicked.connect(self._open_icon_picker)
        self._banner.hero_btn.hide()
        self._banner.icon_btn.hide()
        self._pending_icon_path = ""
        self._iw = None
        self._banner.setFraming(self.game.get("banner_zoom") or 1.0,
                                50.0 if self.game.get("banner_pos") is None
                                else self.game.get("banner_pos"),
                                pos_x=50.0 if self.game.get("banner_pos_x") is None
                                else self.game.get("banner_pos_x"))
        self._pending_hero_path = ""
        self._hw = None
        self._auto_hw = None
        self._v2_refresh_banner()

        # ── Body: section bar + pane (horizontal tabs, full width) ──────────
        body = QWidget()
        bh = QVBoxLayout(body)
        bh.setContentsMargins(20, 12, 20, 14)
        bh.setSpacing(12)
        nav, nv = _v2_segbar()
        pane = QFrame()
        pane.setObjectName("settingsSection")
        pane.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        pv = QVBoxLayout(pane)
        # settingsSection already pads 4 px, so this lands at 16 / 14.
        pv.setContentsMargins(12, 10, 12, 10)
        pv.setSpacing(0)
        self._v2_stack = QStackedWidget()
        pv.addWidget(self._v2_stack)
        bh.addWidget(nav, 0)
        bh.addWidget(pane, 1)
        layout.addWidget(body, 1)
        self._v2_nav = {}
        self._v2_pages = {}

        def _add(key, icon, label, page):
            item = _SegTab(icon, label)
            item.clicked.connect(lambda _=False, k=key: self._v2_go(k))
            nv.addWidget(item, 1)
            # Each section scrolls on its own. At 784 px nothing needs to, but
            # _lock_height clamps to short screens (768p laptops) and the
            # pages have no squash room — without this the tallest one would
            # overlap itself instead of scrolling.
            sa = QScrollArea()
            sa.setWidgetResizable(True)
            sa.setFrameShape(QFrame.Shape.NoFrame)
            sa.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            sa.setObjectName("v2Scroll")
            page.setObjectName("v2Page")
            # The page is ALWAYS exactly the viewport's width. Left to its
            # minimum size hint, any one child that measures wider than the
            # pane (long text in a label or combo, a bigger system font)
            # widens the whole page, and the scroll area — horizontal bar off —
            # silently clips every field on its right edge. Ignored + no
            # layout-imposed minimum: width comes from the viewport only, and
            # an oversized child elides/clips on its own instead of taking
            # every input with it. Height still honours the content (vertical
            # policy untouched), so the page scrolls rather than squashing.
            page.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            page.layout().setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
            # Viewport + page must not paint, or they show as a darker block
            # inside the card (they default to the dialog background). Set
            # BEFORE the page goes in: a stylesheet set on a parent re-polishes
            # every child already under it, and the page holds the whole tab.
            sa.setStyleSheet(
                "QScrollArea#v2Scroll, QWidget#qt_scrollarea_viewport,"
                " QWidget#v2Page { background: transparent; border: none; }")
            sa.setWidget(page)
            self._v2_stack.addWidget(sa)
            self._v2_nav[key] = item
            self._v2_pages[key] = sa

        # ── Game ────────────────────────────────────────────────────────────
        pg, v = self._v2_page()
        self._install_dir_input.setCursorPosition(0)
        if is_steam:
            self.steam_hint.setVisible(False)
            _ro_bg, _ro_fg = _t("#26262b", "#e6e6ea"), _t("#a1a1aa", "#52525b")
            self._install_dir_input.setStyleSheet(
                f"QLineEdit#dlgInput {{ background: {_ro_bg}; color: {_ro_fg}; }}")
            self._steam_name_lbl.setStyleSheet(
                f"QLabel#dlgReadOnly {{ background: {_ro_bg}; color: {_t('#d4d4d8', '#3f3f46')}; }}")
            _appid = QLabel(f"appid {self.game.get('exe_path', '')}")
            _appid.setObjectName("fieldHint")
            v.addWidget(self._v2_field("Steam game", self._src_stack, _appid))
            v.addWidget(self._v2_field("Install folder", self._install_dir_widget))
        else:
            _exe_lbl = (f"{UTIL_NOUN} executable" if is_tool else
                        "GOG game" if (cur == "gog" and getattr(self, "_gog_mode", "") == "import")
                        else "Game executable")
            v.addWidget(self._v2_field(_exe_lbl, self._src_stack))
            if not is_tool:
                v.addWidget(self._v2_field("Install folder", self._install_dir_widget))
            if getattr(self, "_prefix_dropdown_widget", None) is not None:
                v.addWidget(self._v2_field("Wine prefix", self._prefix_dropdown_widget))
            if is_tool:
                # UI scale is a property of the tool's prefix run, so it sits
                # with the prefix picker rather than under the Proton build.
                v.addWidget(self._v2_field("UI scale", self._tool_dpi_combo))
            self._use_nwjs_cb.setSwitch("Runs RPG Maker MV/MZ without Wine",
                                        label="NW.js runtime")
            v.addWidget(self._v2_take(self._use_nwjs_cb))
        v.addWidget(self._v2_take(self._store_hint_widget))
        v.addWidget(self._v2_sep())
        self.store_url_input.setPlaceholderText("Shown in the card's right-click menu")
        v.addWidget(self._v2_field("Store page", self.store_url_input))
        # Graphics API hint, pinned to the card's bottom-left corner the way
        # "Game supports:" is on the Display tab. Stretch and label share one
        # container so the page's row spacing isn't added above the label.
        _dx_lbl = self._dx_hint_label(is_tool)
        if _dx_lbl is not None:
            _tail = QWidget()
            _tl = QVBoxLayout(_tail)
            _tl.setContentsMargins(0, 0, 0, 0)
            _tl.setSpacing(0)
            _tl.addStretch(1)
            _tl.addWidget(_dx_lbl)
            v.addWidget(_tail, 1)
        else:
            v.addStretch(1)
        _add("game", "game-controller", UTIL_NOUN if is_tool else "Game", pg)

        # ── Proton (Proton/GOG games and tools) ─────────────────────────────
        if is_pg:
            pg, v = self._v2_page()
            v.addWidget(self._v2_take(self.proton_selector))
            self._v2_fixes_box = QWidget()
            fv = QVBoxLayout(self._v2_fixes_box)
            fv.setContentsMargins(0, 0, 0, 0)
            fv.setSpacing(12)
            fv.addWidget(self._v2_sep())
            fv.addWidget(self._v2_sub("Fixes"))
            grid = QGridLayout()
            grid.setContentsMargins(0, 0, 0, 0)
            grid.setHorizontalSpacing(12)
            # Two page rows (12 each) between fixes: every fix is two lines,
            # and at 12 the nine read as one block.
            grid.setVerticalSpacing(24)
            for _col in range(3):
                grid.setColumnStretch(_col, 1)
            # Three columns now the card is full width; the sync switches
            # (ntsync → fsync → esync) stay together in the middle column.
            _fixes = (
                (self._use_wayland_cb,   "Wayland",         "Wine Wayland driver",    False),
                (self._no_ntsync_cb,     "ntsync",          "Kernel sync, fastest",   True),
                (self._use_wined3d_cb,   "wined3d",         "OpenGL vs DXVK",         False),
                (self._use_gstreamer_cb, "Force GStreamer", "Fixes black videos",     False),
                (self._no_fsync_cb,      "fsync",           "ntsync fallback",        True),
                (self._use_wow64_cb,     "wow64",           "32-bit on 64-bit Wine",  False),
                (self._vn_jp_locale_cb,  "Japanese locale", "Fixes garbled JP text",  False),
                (self._no_esync_cb,      "esync",           "Older fallback",         True),
                (self._legacy_dx_cb,     "Legacy DirectX",  "D3D7/8 via Vulkan",      False),
            )
            for _i, (_cb, _lb, _ds, _inv) in enumerate(_fixes):
                _cb.setSwitch(_ds, inverted=_inv, label=_lb)
                # Top-aligned: labels stay on one line with their neighbours'
                # even if a description is ever left empty.
                grid.addWidget(self._v2_take(_cb), _i // 3, _i % 3, Qt.AlignmentFlag.AlignTop)
            fv.addLayout(grid)
            v.addWidget(self._v2_fixes_box)
            v.addStretch(1)
            _add("proton", "cpu", "Proton/Wine" if is_tool else "Proton", pg)

        # ── Display ─────────────────────────────────────────────────────────
        if not is_tool:
            pg, v = self._v2_page()
            if is_steam:
                self._hdr_cb.setSwitch("Turns on HDR for the monitor and the game")
                self._hdr_tooltip_base = (
                    "Switches the monitor into HDR while the game runs (kscreen-doctor\n"
                    "or gdctl) and adds the HDR variables to the Steam launch line below.")
                self._hdr_cb.setToolTip(self._hdr_tooltip_base)
                # One switch for both halves: the monitor (hdr_enabled) and the
                # generated launch line (_st_hdr). Either one on opens as on.
                if self._st_hdr.isChecked() and not self._hdr_cb.isChecked():
                    self._hdr_cb.setChecked(True)
                self._st_hdr.setChecked(self._hdr_cb.isChecked())
                self._hdr_cb.toggled.connect(self._st_hdr.setChecked)
                v.addWidget(self._v2_take(self._hdr_cb))
                self._st_gamescope.setSwitch("", label="Gamescope")
                # Size fields on the switch's own row (right-aligned, like the
                # value combos beside MangoHud / FSR4) — one row instead of two.
                _gs = QWidget()
                _gsh = QHBoxLayout(_gs)
                _gsh.setContentsMargins(0, 0, 0, 0)
                _gsh.setSpacing(8)
                _gsh.addWidget(self._v2_take(self._st_gamescope), 1)
                for _e, _wd, _sep in ((self._st_gs_w, 72, "×"), (self._st_gs_h, 72, "@"),
                                      (self._st_gs_r, 60, None)):
                    self._v2_take(_e)
                    _e.setFixedSize(_wd, 32)
                    _e.setAlignment(Qt.AlignmentFlag.AlignCenter)
                    _gsh.addWidget(_e)
                    if _sep:
                        _sl = QLabel(_sep)
                        _sl.setObjectName("fieldHint")
                        _gsh.addWidget(_sl)
                self._st_gs_r.setPlaceholderText("Hz")
                for _e in (self._st_gs_w, self._st_gs_h, self._st_gs_r):
                    _e.setEnabled(self._st_gamescope.isChecked())
                    self._st_gamescope.toggled.connect(_e.setEnabled)
                v.addWidget(_gs)
                self._st_mangohud.setSwitch("Performance overlay", label="MangoHud")
                self._st_fps_combo.setItemText(0, "No FPS cap")
                self._sync_mh_desc()
                v.addWidget(self._v2_row(self._st_mangohud, self._st_fps_combo))
            else:
                self._hdr_cb.setSwitch("")
                self._gamescope_cb.setSwitch("")
                if is_pg:
                    self._fsr4_cb.setSwitch("", label="FSR4 upgrade")
                # HDR and Gamescope (plain switches) share the first row, half
                # each; MangoHud has the second row to itself with its FPS cap
                # on the right, as Steam games and Upscaling have it. The old
                # 2x2 grid put the cap under MangoHud but beside Gamescope, so
                # it read either way. Two rows, not three: the page has no
                # height to spare above the rt-upscaler block.
                self._mangohud_cb.setSwitch("Performance overlay")
                self._fps_limit_combo.setItemText(0, "No FPS cap")
                self._sync_mh_desc()
                _pair = QWidget()
                _ph = QHBoxLayout(_pair)
                _ph.setContentsMargins(0, 0, 0, 0)
                _ph.setSpacing(12)
                _ph.addWidget(self._v2_solo(self._hdr_cb), 1)
                _ph.addWidget(self._v2_solo(self._gamescope_cb), 1)
                # FSR4 upgrade: a plain switch like these two, so it joins
                # their row (needs a Proton runner, so Proton/GOG only).
                if is_pg:
                    _ph.addWidget(self._v2_solo(self._fsr4_cb), 1)
                v.addWidget(_pair)
                v.addWidget(self._v2_sep())     # MangoHud + its cap read as their own row
                v.addWidget(self._v2_row(self._mangohud_cb, self._fps_limit_combo))
            v.addWidget(self._v2_sep())
            _uh = QHBoxLayout()
            _uh.setContentsMargins(0, 0, 0, 0)
            _uh.addWidget(self._v2_sub("OptiScaler" if is_pg else "Upscaling"))
            _uh.addStretch(1)
            v.addLayout(_uh)
            if is_steam:
                self._st_fsr4_sw = NAGOCheckBox()
                self._st_fsr4_sw.setSwitch("Swaps FSR 3.1 for FSR 4", label="FSR4 upgrade")
                self._st_opti_sw = NAGOCheckBox()
                self._st_opti_sw.setSwitch("Replaces the game's upscaler", label="OptiScaler")
                self._st_fsr4_sw.setToolTip(
                    "Upgrades FSR 3.1+ games to FSR 4 (newest your Proton has).\n"
                    "Pin a version: PROTON_FSR4_UPGRADE=4.0.0 in Env.\n"
                    "Needs GE-Proton or Proton-CachyOS.")
                self._v2_bind_steam_combo(self._st_fsr4_sw, self._st_fsr4_combo, "1")
                self._v2_bind_steam_combo(self._st_opti_sw, self._st_opti_combo, "auto")
                # OptiScaler (switch + dropdown) above FSR4 (switch only), so
                # the row without a dropdown is the last one, not a hole in
                # the dropdown column between two that have one.
                v.addWidget(self._v2_row(self._st_opti_sw, self._st_opti_combo))
                v.addWidget(self._v2_solo(self._st_fsr4_sw))
            else:
                if is_pg:
                    # OptiScaler section: OptiScaler + its DLL name, As ASI +
                    # the loader name, OptiPatcher + the ini buttons. The
                    # dropdowns and buttons share one right-hand column. With
                    # OptiScaler off its rows grey out instead of hiding, so
                    # the page doesn't jump.
                    self._opti_cb.setSwitch("Replaces the game's upscaler")
                    self._opti_asi_cb.setSwitch("Load through an ASI loader", label="As ASI")
                    self._opti_patcher_cb.setSwitch("DLSS inputs without spoofing",
                                                    label="OptiPatcher")
                    v.addWidget(self._v2_row(self._opti_cb, self._opti_dll_combo))
                    v.addWidget(self._v2_row(self._opti_asi_cb, self._opti_loader_combo))
                    _prow = QWidget()
                    _prh = QHBoxLayout(_prow)
                    _prh.setContentsMargins(0, 0, 0, 0)
                    _prh.setSpacing(8)
                    _prh.addWidget(self._v2_take(self._opti_patcher_cb), 1,
                                   Qt.AlignmentFlag.AlignVCenter)
                    for _b in (self._opti_ini_edit_btn, self._opti_ini_reset_btn):
                        _prh.addWidget(self._v2_take(_b), 0, Qt.AlignmentFlag.AlignVCenter)
                    v.addWidget(_prow)
                    v.addWidget(self._v2_take(self._opti_warn_lbl))
                # Works on Wayland sessions too: the launch path forces the game
                # onto XWayland (PROTON_ENABLE_WAYLAND=0 / SDL x11) so the
                # upscaler can capture it. "X11 only" read as "not on Wayland".
                self._upscale_cb.setSwitch("AI window upscaling via XWayland")
                # Short model names — the long "fast — default, recommended"
                # labels cannot fit beside a switch.
                # Closed box: model + short hint; open list: two columns with
                # the full hint. Hints only state what `upscale --help-all`
                # says (order = quality, fast = default, none = scaler only).
                # Saving still uses itemData (the model name).
                _mhint = {"none": ("no AI", "no AI model, scaler only"),
                          "veryfast": ("fastest", "fastest, lowest quality"),
                          "fast": ("default", "default"),
                          "8x32": ("best", "highest quality, slowest")}
                for _i in range(self._upscale_model_combo.count()):
                    _mv = self._upscale_model_combo.itemData(_i)
                    _sh, _full = _mhint.get(_mv, ("", ""))
                    self._upscale_model_combo.setItemText(
                        _i, f"{_mv}{_COMBO_SEP}{_sh}" if _sh else _mv)
                    if _full:
                        self._upscale_model_combo.setItemData(_i, _full, _COMBO_DETAIL_ROLE)
                self._upscale_model_combo.setMinimumContentsLength(0)
                self._upscale_model_combo.setToolTip(
                    "Upscaler model, fastest to highest quality:\n"
                    "veryfast, faster, fast (default), 3x12 … 8x32.\n"
                    "4x24 is the balanced pick.")
                # In-game upscaling (FSR4 / OptiScaler) vs window upscaling
                # (rt-upscaler) — different kinds of tool, so a rule between.
                if is_pg:
                    v.addWidget(self._v2_sep())
                # rt-upscaler block. Left column: the switch, and under it the
                # model dropdown stretched to the switch's own width (switch +
                # "AI window upscaling via XWayland"); the layout measures that at
                # runtime, so it follows the real font. Right column: the crop
                # boxes 2x2 in the dropdown column (_V2_COMBO_W), top/bottom on
                # the switch's row, left/right on the dropdown's. Rows 6 px
                # apart so the 2x2 stays tight.
                _W = self._V2_COMBO_W
                _cw = (_W - 6) // 2
                for _i, _e in enumerate(self._upscale_crop_edits):
                    self._v2_take(_e)
                    _e.setMinimumWidth(0)
                    _e.setFixedSize(_cw if _i % 2 == 0 else _W - 6 - _cw, 34)

                def _crop_pair(a, b, h):
                    bx = QWidget()
                    bx.setFixedSize(_W, h)
                    hh = QHBoxLayout(bx)
                    hh.setContentsMargins(0, 0, 0, 0)
                    hh.setSpacing(6)
                    hh.addWidget(a, 0, Qt.AlignmentFlag.AlignVCenter)
                    hh.addWidget(b, 0, Qt.AlignmentFlag.AlignVCenter)
                    return bx
                _rtb = QWidget()
                _rth = QHBoxLayout(_rtb)
                _rth.setContentsMargins(0, 0, 0, 0)
                _rth.setSpacing(12)
                _lcol = QWidget()
                _lv = QVBoxLayout(_lcol)
                _lv.setContentsMargins(0, 0, 0, 0)
                _lv.setSpacing(6)
                # The switch sits in a row as tall as a crop box (34), so the
                # dropdown under it lines up with left/right. The column is at
                # least the crop column's width: it used to borrow its width
                # and height from the switch's second text line, and with
                # that line gone the boxes overlapped and the dropdown shrank.
                _lv.addWidget(self._v2_solo(self._upscale_cb))
                _lcol.setMinimumWidth(_W)
                self._v2_take(self._upscale_model_combo)
                self._upscale_model_combo.setMinimumWidth(0)
                self._upscale_model_combo.setMaximumWidth(16777215)
                self._upscale_model_combo.setFixedHeight(34)
                self._upscale_model_combo.setSizePolicy(
                    QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
                _lv.addWidget(self._upscale_model_combo)
                _lcol.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
                _rth.addWidget(_lcol, 0, Qt.AlignmentFlag.AlignTop)
                _rth.addStretch(1)
                _rcol = QWidget()
                _rv = QVBoxLayout(_rcol)
                _rv.setContentsMargins(0, 0, 0, 0)
                _rv.setSpacing(6)
                _rv.addWidget(_crop_pair(self._upscale_crop_edits[0],
                                         self._upscale_crop_edits[1],
                                         max(34, self._upscale_cb.sizeHint().height())))
                _rv.addWidget(_crop_pair(self._upscale_crop_edits[2],
                                         self._upscale_crop_edits[3], 34))
                _rth.addWidget(_rcol, 0, Qt.AlignmentFlag.AlignTop)
                v.addWidget(_rtb)
                # Model and crop boxes only while rt-upscaler is on.
                def _rt_vis(on, rc=_rcol):
                    self._upscale_model_combo.setVisible(on)
                    rc.setVisible(on)
                _rt_vis(self._upscale_cb.isChecked())
                self._upscale_cb.toggled.connect(_rt_vis)
            # What the game ships (_run_fsr_scan): pinned to the bottom of the
            # card, on the switches' left edge; wraps instead of widening the
            # dialog. Steam entries included. The stretch and the label share
            # one container so the page's 12 px row spacing isn't added above
            # the label — the Steam card (shorter, the command box sits below
            # it) has only ~19 px of slack and would otherwise scroll.
            self._fsr_detect_lbl.setWordWrap(True)
            # Show a placeholder from the start for games that get a scan, so
            # the dialog sizes itself with the line in place. The scan result
            # arrives after the dialog has picked its height; a line that only
            # appeared then pushed the Steam card into scrolling.
            if (self.game and self.game.get("id") and
                    (self.game.get("game_type") or "").lower() in ("proton", "gog", "steam")):
                self._fsr_detect_lbl.setTextFormat(Qt.TextFormat.RichText)
                self._fsr_detect_lbl.setStyleSheet("font-size: 13px;")
                self._fsr_detect_lbl.setText(
                    f'<span style="color:{_t("#71717a", "#a1a1aa")};">Checking game files…</span>')
                self._fsr_detect_lbl.setVisible(True)
            _tail = QWidget()
            _tl = QVBoxLayout(_tail)
            _tl.setContentsMargins(0, 0, 0, 0)
            _tl.setSpacing(0)
            _tl.addStretch(1)
            _tl.addWidget(self._v2_take(self._fsr_detect_lbl))
            v.addWidget(_tail, 1)
            _add("display", "monitor", "Display", pg)

        # ── Launch ──────────────────────────────────────────────────────────
        pg, v = self._v2_page()
        if is_steam:
            v.addWidget(self._v2_sub("Fixes"))
            self._st_ntsync_sw = NAGOCheckBox()
            self._st_ntsync_sw.setSwitch("Kernel sync, fastest", label="ntsync")
            # on = let Proton decide (auto); off = force it off. A saved "on"
            # (force on) also reads as on and is left exactly as stored.
            self._st_ntsync_sw.setChecked(self._st_ntsync_combo.currentData() != "off")

            def _ntsync_sw(on):
                _want = ("" if self._st_ntsync_combo.currentData() == "off" else
                         self._st_ntsync_combo.currentData()) if on else "off"
                _i = self._st_ntsync_combo.findData(_want)
                if _i >= 0:
                    self._st_ntsync_combo.setCurrentIndex(_i)
            self._st_ntsync_sw.toggled.connect(_ntsync_sw)
            grid = QGridLayout()
            grid.setContentsMargins(0, 0, 0, 0)
            grid.setHorizontalSpacing(12)
            grid.setVerticalSpacing(24)     # same as the Proton page's Fixes
            for _col in range(3):
                grid.setColumnStretch(_col, 1)
            # Sync switches across the top row, the other two under them —
            # two rows, so the card stays short and the command box grows.
            _sfix = (
                (self._st_ntsync_sw, None,              None,                    False, 0, 0),
                (self._st_no_fsync,  "fsync",           "ntsync fallback",       True,  0, 1),
                (self._st_no_esync,  "esync",           "Older fallback",        True,  0, 2),
                (self._st_wow64,     "wow64",           "32-bit on 64-bit Wine", False, 1, 0),
                (self._st_jp_locale, "Japanese locale", "Fixes garbled JP text", False, 1, 1),
                (self._st_legacy_dx, "Legacy DirectX",  "D3D7/8 via Vulkan",     False, 1, 2),
            )
            for _cb, _lb, _ds, _inv, _r, _cl in _sfix:
                if _lb is not None:
                    _cb.setSwitch(_ds, inverted=_inv, label=_lb)
                grid.addWidget(self._v2_take(_cb), _r, _cl, Qt.AlignmentFlag.AlignTop)
            v.addLayout(grid)
            v.addWidget(self._v2_sep())
            v.addWidget(self._v2_field("Environment variables", self._st_env_input))
            # Steam: NAGO knows only the install folder — look where an .exe is
            # (game_bin_folders).
            _idir = (self.game.get("install_dir") or "").strip()

            def _st_opti():
                # "auto" leaves protonfixes on its own default, dxgi.dll.
                _d = self._st_opti_combo.currentData() or ""
                return "dxgi" if _d == "auto" else _d[:-4] if _d.endswith(".dll") else _d
            _dh = self._v2_dll_hint(
                self._st_env_input, lambda: game_bin_folders(_idir), _st_opti)
            self._st_opti_combo.currentIndexChanged.connect(_dh._sync)
            v.addWidget(_dh)
            v.addWidget(self._v2_field("Game arguments", self._st_args_input))
        else:
            v.addWidget(self._v2_field("Arguments", self.launch_args_input))
            self.pre_launch_input.setPlaceholderText(f"Command to run before the {self._noun} starts")
            self.post_exit_input.setPlaceholderText(f"Command to run after the {self._noun} closes")
            self.pre_launch_input.setPlaceholderText(f"Before the {self._noun} starts")
            self.post_exit_input.setPlaceholderText(f"After the {self._noun} closes")
            _hk = QHBoxLayout()
            _hk.setContentsMargins(0, 0, 0, 0)
            _hk.setSpacing(12)
            _hk.addWidget(self._v2_field("Before launch", self.pre_launch_input), 1)
            _hk.addWidget(self._v2_field("After exit", self.post_exit_input), 1)
            v.addLayout(_hk)
            v.addWidget(self._v2_field("Environment variables", self.env_vars_input))
            # Wine entries: mod-loader DLLs beside the exe, and override typos.
            if cur in ("proton", "gog"):
                def _exe_dir():
                    # The exe's folder, plus the rest of the install: the
                    # entry may be a starter exe at the root of an Unreal
                    # game whose real exe (and mods) sit in Binaries/Win64.
                    # GOG keeps its exe in its own fields (Browse path or
                    # Import pick), not exe_input — _current_exe_from_ui
                    # reads whichever one is live.
                    _e = (self._current_exe_from_ui()
                          or (self.game.get("exe_path") or "").strip())
                    _ed = str(Path(_e).parent) if _e else ""
                    _root = (self._install_dir_input.text().strip()
                             if getattr(self, "_install_dir_input", None) is not None else "")
                    return game_bin_folders(_root or _ed, _ed)
                def _opti():
                    if not (self._opti_cb.isChecked() and self._opti_cb.isEnabled()):
                        return ""
                    return self._opti_override_name()
                _dh = self._v2_dll_hint(self.env_vars_input, _exe_dir, _opti)
                self._active_exe_input().textChanged.connect(_dh._rescan)
                if cur == "gog":
                    self.gog_exe_input.textChanged.connect(_dh._rescan)
                    self.gog_combo.currentIndexChanged.connect(_dh._rescan)
                    self._gog_dll_rescan = _dh._rescan
                if getattr(self, "_install_dir_input", None) is not None:
                    self._install_dir_input.textChanged.connect(_dh._rescan)
                self._opti_cb.toggled.connect(_dh._sync)
                self._opti_dll_combo.currentIndexChanged.connect(_dh._sync)
                self._opti_loader_combo.currentIndexChanged.connect(_dh._sync)
                v.addWidget(_dh)
            # Footer, pinned to the card's bottom (the stretch goes above it):
            # GOG online, then the shader cache — each behind a separator, so
            # the text fields stay together at the top.
            v.addStretch(1)
            if cur == "gog" and not is_tool:
                v.addWidget(self._v2_sep())
                self.use_comet_chk.setSwitch("Achievements, friends, invites",
                                             label="GOG online (comet)")
                v.addWidget(self._v2_take(self.use_comet_chk))
            # Per-game shader cache (_game_shader_cache_dir): size + Clear.
            # Here rather than on Proton: native games have one too and no
            # Proton tab. Edit only, games only — Steam keeps its own, tools
            # get none.
            # Only while the Settings switch is on — off, there's no
            # per-game folder to size or clear.
            if self.game.get("id") and not is_tool and _per_game_shader_cache_on():
                v.addWidget(self._v2_sep())
                v.addWidget(self._v2_field("Shader cache", self._build_shader_cache_row()))
        if is_steam:
            v.addStretch(1)
        _add("launch", "terminal-window", "Launch", pg)

        # ── Save backups ────────────────────────────────────────────────────
        # Tools have no saves (ludusavi matches GAME titles) — the card is
        # built hidden for them, so no section either.
        if getattr(self, "_bk_card_frame", None) is not None and not is_tool:
            pg, v = self._v2_page()
            _bf = self._v2_take(self._bk_card_frame)
            _bf.setObjectName("bkFlat")
            _bf.setStyleSheet("QFrame#bkFlat { background: transparent; border: none; }")
            _bf.layout().setContentsMargins(0, 0, 0, 0)
            _bf.layout().setSpacing(12)
            self._bk_title_lbl.setText("LAST BACKUPS")
            self._bk_title_lbl.setObjectName("sectionLabel")
            self._bk_title_lbl.style().unpolish(self._bk_title_lbl)
            self._bk_title_lbl.style().polish(self._bk_title_lbl)
            _bf.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
            v.addWidget(_bf)
            v.addStretch(1)
            _add("backup", "floppy-disk", "Save backups", pg)

        # ── Steam: the generated line, always in view above the footer ──────
        if is_steam:
            # The real generated text box (_st_output), two lines tall: long
            # lines wrap and the box scrolls — the whole command is readable
            # and selectable, not cut off with "…".
            _sw = QWidget()
            _sh = QHBoxLayout(_sw)
            _sh.setContentsMargins(20, 0, 20, 14)
            _sh.setSpacing(10)
            _sl = QLabel("STEAM")
            _sl.setObjectName("sectionLabel")
            _sh.addWidget(_sl, 0, Qt.AlignmentFlag.AlignVCenter)
            self._v2_take(self._st_output)
            self._st_output.setMinimumHeight(0)
            # Exactly three lines tall (measured from the polished mono font),
            # so no half-cut line peeks in — anything longer scrolls. Was four;
            # three gives the Display card room for the "Game supports" line
            # without growing the dialog past 784.
            self._st_output.ensurePolished()
            self._st_output.document().setDocumentMargin(3)
            # Measured from a real 3-line layout of the same document (font,
            # margin), not from integer lineSpacing — fractional scaling and
            # font leading make that come up a pixel short, which shows a
            # scrollbar on exactly three lines. +12 QSS padding, +2 border,
            # +2 slack.
            _probe = self._st_output.document().clone(self._st_output)
            _probe.setTextWidth(1000)
            _probe.setPlainText("M\nM\nM")
            _probe_h = int(_probe.size().height() + 0.999)
            _probe.deleteLater()
            self._st_output.setFixedHeight(_probe_h + 12 + 2 + 2)
            self._st_output.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
            self._st_output.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            self._st_output.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            _sh.addWidget(self._st_output, 1)
            self._v2_take(self._st_copy_btn)
            self._st_copy_btn.setIcon(QIcon())
            self._st_copy_btn.setText("Copy")
            self._st_copy_btn.setObjectName("primary")
            self._st_copy_btn.setMinimumWidth(0)
            self._st_copy_btn.setMaximumWidth(16777215)
            self._st_copy_btn.setFixedHeight(36)
            self._st_copy_btn.style().unpolish(self._st_copy_btn)
            self._st_copy_btn.style().polish(self._st_copy_btn)
            _sh.addWidget(self._st_copy_btn, 0, Qt.AlignmentFlag.AlignVCenter)
            layout.addWidget(_sw)

        # ── Live status lines in the nav ────────────────────────────────────
        _watch_toggles = [getattr(self, n, None) for n in (
            "_hdr_cb", "_gamescope_cb", "_mangohud_cb", "_fsr4_cb", "_opti_cb",
            "_upscale_cb", "_use_wayland_cb", "_bk_use_ludusavi_cb", "_bk_auto_cb",
            "_st_gamescope", "_st_mangohud", "_st_wow64", "_st_jp_locale",
            "_st_legacy_dx", "_legacy_dx_cb",
            "_st_no_esync", "_st_no_fsync", "_use_nwjs_cb", "use_comet_chk")]
        for _w in _watch_toggles:
            if _w is not None:
                _w.toggled.connect(lambda _c=False: self._v2_refresh_status())
        for _c in (self.proton_selector.combo, self._fps_limit_combo,
                   getattr(self, "_st_fsr4_combo", None), getattr(self, "_st_opti_combo", None),
                   getattr(self, "_st_ntsync_combo", None), getattr(self, "_st_fps_combo", None)):
            if _c is not None:
                _c.currentIndexChanged.connect(lambda _i=0: self._v2_refresh_status())
        for _e in (self.exe_input, self.launch_args_input, self.env_vars_input,
                   self.pre_launch_input, self.post_exit_input, self.gog_exe_input,
                   getattr(self, "_st_env_input", None), getattr(self, "_st_args_input", None)):
            if _e is not None:
                _e.textChanged.connect(lambda _t="": self._v2_refresh_status())
        self.gog_combo.currentIndexChanged.connect(lambda _i=0: self._v2_refresh_status())

        # Games open on Display, the most used tab; tools (no Display tab) on
        # their first one.
        self._v2_go("display" if "display" in self._v2_pages else "game")
        self._v2_refresh_status()
        QTimer.singleShot(0, self._v2_auto_hero)

    def _v2_bind_steam_combo(self, sw, combo, default_on):
        """Steam FSR4 / OptiScaler: a switch in front of the existing combo.
        The combo keeps its "Off" item, so the generator and the saved JSON
        are untouched — the switch just drives it to Off and back."""
        sw.setChecked(bool(combo.currentData()))
        combo.setEnabled(sw.isChecked())

        def _on_sw(on):
            combo.setEnabled(on)
            if on and not combo.currentData():
                _i = combo.findData(default_on)
                combo.setCurrentIndex(_i if _i >= 0 else 1)
            elif not on and combo.currentData():
                combo.setCurrentIndex(combo.findData(""))

        def _on_combo(_i):
            _has = bool(combo.currentData())
            if _has != sw.isChecked():
                sw.blockSignals(True)
                sw.setChecked(_has)
                sw.blockSignals(False)
                combo.setEnabled(_has)
        sw.toggled.connect(_on_sw)
        combo.currentIndexChanged.connect(_on_combo)

    def _v2_go(self, key: str):
        if key not in self._v2_pages:
            return
        self._v2_stack.setCurrentWidget(self._v2_pages[key])
        for k, it in self._v2_nav.items():
            it.setActive(k == key)
        # No _fit_v2_height here: re-measuring on every tab switch resized
        # the dialog going to Save backups and back (that page fills in its
        # counts after opening). Measured once on open, and when Display
        # grows a warning line.
        if key == "backup" and hasattr(self, "_bk_list"):
            self._bk_list_seen = True
            self._bk_list_load()

    def _v2_sync_nav(self):
        """Proton section: gone while NW.js runs the game; for a tool on
        System Wine the Fixes block goes (the selector itself stays — that is
        how you switch back)."""
        if not getattr(self, "_edit_v2", False):
            return
        _nwjs = (hasattr(self, "_use_nwjs_cb") and self._use_nwjs_cb.isChecked()
                 and self._entity != "tool")
        it = self._v2_nav.get("proton")
        if it is not None:
            it.setVisible(not _nwjs)
            if _nwjs and self._v2_stack.currentWidget() is self._v2_pages.get("proton"):
                self._v2_go("game")
        box = getattr(self, "_v2_fixes_box", None)
        if box is not None:
            box.setVisible(self.proton_selector.selected_path() != SYSTEM_WINE_SENTINEL)

    def _v2_refresh_status(self):
        nav = getattr(self, "_v2_nav", None)
        if not nav:
            return
        g = self.game
        kind = g.get("game_type", "proton")
        on = lambda n: bool(getattr(self, n, None) is not None and getattr(self, n).isChecked())
        try:
            if kind == "steam":
                nav["game"].setStatus(f"appid {g.get('exe_path', '')}")
            else:
                if kind == "gog" and getattr(self, "_gog_mode", "") == "import":
                    _gd = self.gog_combo.currentData() or {}
                    _exe = (_gd.get("exe_path") if isinstance(_gd, dict) else "") or g.get("exe_path", "")
                elif kind == "gog":
                    _exe = self.gog_exe_input.text().strip() or g.get("exe_path", "")
                else:
                    _exe = self._active_exe_input().text().strip()
                nav["game"].setStatus(Path(_exe).name if _exe else "No executable")
        except Exception:
            pass
        if "proton" in nav:
            if self.proton_selector.selected_path() == SYSTEM_WINE_SENTINEL:
                nav["proton"].setStatus("System Wine")
            else:
                _t2 = self.proton_selector.combo.currentText()
                _t2 = _t2.partition(_COMBO_SEP)[0].strip()
                _t2 = re.sub(r"\s*\(.*?\)\s*$", "", _t2).strip()
                if on("_use_wayland_cb"):
                    _t2 += " · Wayland"
                nav["proton"].setStatus(_t2)
        if "display" in nav:
            parts = []
            if on("_hdr_cb"):
                parts.append("HDR")
            if kind == "steam":
                if on("_st_gamescope"):
                    parts.append("Gamescope")
                _sfps = self._st_fps_combo.currentData() or 0
                if on("_st_mangohud"):
                    parts.append(f"{_sfps} FPS" if _sfps else "MangoHud")
                elif _sfps:
                    parts.append(f"{_sfps} FPS")
                if self._st_fsr4_combo.currentData():
                    parts.append("FSR4")
                if self._st_opti_combo.currentData():
                    parts.append("OptiScaler")
            else:
                if on("_gamescope_cb"):
                    parts.append("Gamescope")
                _fps = self._fps_limit_combo.currentData() or 0
                if on("_mangohud_cb"):
                    parts.append(f"{_fps} FPS" if _fps else "MangoHud")
                elif _fps and self._fps_limit_combo.isEnabled():
                    parts.append(f"{_fps} FPS")
                if on("_fsr4_cb") and kind in ("proton", "gog"):
                    parts.append("FSR4")
                if on("_opti_cb") and kind in ("proton", "gog"):
                    parts.append("OptiScaler")
                if on("_upscale_cb"):
                    parts.append("rt-upscaler")
            nav["display"].setStatus(" · ".join(parts) if parts else "Defaults")
        if kind == "steam":
            parts = []
            if self._st_ntsync_combo.currentData() == "off":
                parts.append("ntsync off")
            for n, lb in (("_st_no_fsync", "fsync off"), ("_st_no_esync", "esync off"),
                          ("_st_wow64", "wow64"), ("_st_jp_locale", "JP locale"),
                          ("_st_legacy_dx", "legacy DX")):
                if on(n):
                    parts.append(lb)
            if self._st_env_input.text().strip() or self._st_args_input.text().strip():
                parts.append("custom")
            nav["launch"].setStatus(" · ".join(parts) if parts else "Defaults")
        else:
            parts = []
            if self.launch_args_input.text().strip():
                parts.append("Arguments")
            if self.pre_launch_input.text().strip() or self.post_exit_input.text().strip():
                parts.append("Hooks")
            if self.env_vars_input.text().strip():
                parts.append("Env vars")
            if on("use_comet_chk") and kind == "gog":
                parts.append("comet")
            nav["launch"].setStatus(" · ".join(parts) if parts else "No arguments or hooks")
        if "backup" in nav:
            _s = "Ludusavi" if on("_bk_use_ludusavi_cb") else "Manual paths"
            if on("_bk_auto_cb"):
                _s += " · on exit"
            nav["backup"].setStatus(_s)

    # ── Banner art ───────────────────────────────────────────────────────────
    def _v2_refresh_banner(self):
        b = getattr(self, "_banner", None)
        if b is None:
            return
        self._v2_refresh_icon_btn()
        ph = getattr(self, "_pending_hero_path", "")
        if ph == "__cleared__":
            hero = ""
        else:
            hero = ph or (self.game.get("hero_path") or "")
        if hero and hero != "-" and Path(hero).exists():
            b.setImagePath(hero)
            return
        pc = self._pending_cover_path
        cover = "" if pc == "__cleared__" else (pc or self.game.get("cover_path") or "")
        b.setImagePath(cover)

    def _v2_auto_hero(self):
        """First Edit of a game with no hero: fetch one quietly, if a
        SteamGridDB key is set. Once per game per session; "-" in hero_path
        means the user removed it on purpose and is never refilled."""
        key = self.config.get("sgdb_key", "").strip().strip('"').strip("'")
        gid = self.game.get("id")
        hp = self.game.get("hero_path") or ""
        if not key or not gid or hp == "-" or (hp and Path(hp).exists()):
            return
        if gid in GameDialog._hero_tried:
            return
        GameDialog._hero_tried.add(gid)
        w = SGDBWorker(key)
        self._auto_hw = w
        w.hero_downloaded.connect(self._on_auto_hero)
        w.finished.connect(w.deleteLater)
        w.finished.connect(lambda: setattr(self, "_auto_hw", None))
        _appid = (self.game.get("exe_path") or "") if self.game.get("game_type") == "steam" else ""
        w.auto_hero(gid, self.game.get("name") or "", _appid, stale=hp)

    def _on_auto_hero(self, _gid: int, path: str):
        self.game["hero_path"] = path
        if not getattr(self, "_pending_hero_path", ""):
            self._v2_refresh_banner()

    def _open_hero_picker(self):
        from .art_dialogs import CoverPickerDialog  # late import: art_dialogs imports this module
        key = self.config.get("sgdb_key", "").strip().strip('"').strip("'")
        name = self.name_input.toPlainText().strip() or self.game.get("name", "")
        dlg = CoverPickerDialog(key, name, self, kind="hero")
        _url, _local, _clr = [None], [None], [False]
        dlg.cover_selected.connect(lambda u: _url.__setitem__(0, u))
        dlg.cover_local.connect(lambda p: _local.__setitem__(0, p))
        dlg.cover_cleared.connect(lambda: _clr.__setitem__(0, True))
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        self._apply_hero_choice(("clear",) if _clr[0] else ("local", _local[0]) if _local[0]
                                else ("url", _url[0]) if _url[0] else None, name)

    def _apply_hero_choice(self, sel, name: str):
        """A hero picked in the art window (or the old hero picker): held as
        pending until the dialog is saved."""
        if not sel:
            return
        key = self.config.get("sgdb_key", "").strip().strip('"').strip("'")
        _clr = [sel[0] == "clear"]
        _local = [sel[1] if sel[0] == "local" else None]
        _url = [sel[1] if sel[0] == "url" else None]
        if _clr[0]:
            self._set_pending_hero("__cleared__")
        elif _local[0]:
            try:
                ART_PATH.joinpath("heroes").mkdir(parents=True, exist_ok=True)
                dest = ART_PATH / "heroes" / f"{slugify(name or 'game')}_0.jpg"
                _Img = _pil_image()
                img = _Img.open(_local[0]).convert("RGB")
                if img.width > 1600:
                    img = img.resize((1600, max(1, round(img.height * 1600 / img.width))),
                                     getattr(getattr(_Img, "Resampling", _Img), "LANCZOS"))
                img.save(str(dest), "JPEG", quality=88, optimize=True)
                self._set_pending_hero(str(dest))
            except Exception as e:
                NAGOMessageBox.warning(self, "Hero error", str(e))
        elif _url[0]:
            self._v2_park(getattr(self, "_hw", None))
            self._hw = SGDBWorker(key)
            self._hw.hero_downloaded.connect(lambda _g, p: self._set_pending_hero(p))
            self._hw.error.connect(lambda e: NAGOMessageBox.warning(self, "Hero error", e))
            self._hw.finished.connect(self._hw.deleteLater)
            self._hw.download_hero(_url[0], 0, name or "game")

    def _current_icon(self) -> str:
        pi = getattr(self, "_pending_icon_path", "")
        if pi == "__cleared__":
            return ""
        cur = pi or ((self.game or {}).get("icon_path") or "")
        return cur if cur and Path(cur).exists() else ""

    def _v2_refresh_icon_btn(self):
        """The button shows the chosen icon, so a pick is visible at once."""
        b = getattr(self, "_banner", None)
        btn = getattr(b, "icon_btn", None) if b is not None else None
        if btn is None:
            return
        cur = self._current_icon()
        btn.setIcon(QIcon(cur) if cur else QIcon())
        btn.setIconSize(QSize(16, 16))
        btn.setText(" Change icon…" if cur else "Change icon…")

    def _open_icon_picker(self):
        from .art_dialogs import CoverPickerDialog  # late import: art_dialogs imports this module
        key = self.config.get("sgdb_key", "").strip().strip('"').strip("'")
        name = self.name_input.toPlainText().strip() or (self.game or {}).get("name", "")
        dlg = CoverPickerDialog(key, name, self, kind="icon")
        _url, _local, _clr = [None], [None], [False]
        dlg.cover_selected.connect(lambda u: _url.__setitem__(0, u))
        dlg.cover_local.connect(lambda p: _local.__setitem__(0, p))
        dlg.cover_cleared.connect(lambda: _clr.__setitem__(0, True))
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        self._apply_icon_choice(("clear",) if _clr[0] else ("local", _local[0]) if _local[0]
                                else ("url", _url[0]) if _url[0] else None, name)

    def _apply_icon_choice(self, sel, name: str):
        if not sel:
            return
        key = self.config.get("sgdb_key", "").strip().strip('"').strip("'")
        _clr = [sel[0] == "clear"]
        _local = [sel[1] if sel[0] == "local" else None]
        _url = [sel[1] if sel[0] == "url" else None]
        if _clr[0]:
            self._set_pending_icon("__cleared__")
        elif _local[0]:
            try:
                self._set_pending_icon(_save_icon_bytes(Path(_local[0]).read_bytes(),
                                                        0, name or "game"))
            except Exception as e:
                NAGOMessageBox.warning(self, "Icon error", str(e))
        elif _url[0]:
            self._v2_park(getattr(self, "_iw", None))
            self._iw = SGDBWorker(key)
            self._iw.icon_downloaded.connect(lambda _g, p: self._set_pending_icon(p))
            self._iw.error.connect(lambda e: NAGOMessageBox.warning(self, "Icon error", e))
            self._iw.finished.connect(self._iw.deleteLater)
            self._iw.download_icon(_url[0], 0, name or "game")

    def _set_pending_icon(self, path: str):
        old = getattr(self, "_pending_icon_path", "")
        if old and old != "__cleared__" and old != path:
            Path(old).unlink(missing_ok=True)
        self._pending_icon_path = path
        self._v2_refresh_icon_btn()

    def _v2_commit_icon(self, gid):
        """Edit Save: pending icon into place as icons/<slug>_<id>.png."""
        pi = getattr(self, "_pending_icon_path", "")
        if not pi:
            return
        old = (self.game or {}).get("icon_path") or ""
        try:
            con = db_con()
            if pi == "__cleared__":
                if old:
                    _p = Path(old)
                    if _p.exists() and ART_PATH in _p.parents:
                        _p.unlink()
                con.execute("UPDATE games SET icon_path='' WHERE id=?", (gid,))
            elif Path(pi).exists():
                _slug = slugify(self.name_input.toPlainText().strip()
                                or (self.game or {}).get("name") or "game")
                final = ART_PATH / "icons" / f"{_slug}_{gid}.png"
                Path(pi).replace(final)
                if old and Path(old) != final:
                    _p = Path(old)
                    if _p.exists() and ART_PATH in _p.parents:
                        _p.unlink()
                con.execute("UPDATE games SET icon_path=? WHERE id=?", (str(final), gid))
            con.commit()
            con.close()
        except Exception as e:
            _NAGOLog.session(f"[warn] icon save failed for game {gid}: {e}")
        self._pending_icon_path = ""

    def _set_pending_hero(self, path: str):
        old = getattr(self, "_pending_hero_path", "")
        if old and old != "__cleared__" and old != path:
            Path(old).unlink(missing_ok=True)
        self._pending_hero_path = path
        # New art, fresh framing — a zoom chosen for the old image rarely fits.
        self._banner.setFraming(1.0, 50.0)
        self._v2_refresh_banner()

    @staticmethod
    def _v2_park(w):
        """Detach a hero worker from the dialog; a running one is kept alive
        until it finishes (same keepalive the cover worker uses)."""
        if w is None:
            return
        try:
            running = w.isRunning()
        except RuntimeError:
            return
        for _sig in (w.hero_downloaded, w.icon_downloaded, w.error):
            try:
                _sig.disconnect()
            except (TypeError, RuntimeError):
                pass
        if running:
            _DETACHED_COVER_WORKERS.add(w)
            w.finished.connect(lambda: _DETACHED_COVER_WORKERS.discard(w))

    def _v2_commit_banner(self):
        """Save: hero file into place + framing. Edit only, game id known."""
        from .art_dialogs import _set_art_src  # late import: art_dialogs imports this module
        gid = self.game.get("id")
        if not gid and getattr(self, "_add_v2", False):
            # Add: no row yet — hand the pending hero and framing to
            # _add_game, which renames it to the new id after the INSERT.
            self._v2_park(getattr(self, "_hw", None))
            self._hw = None
            self.result_data["pending_hero_path"] = getattr(self, "_pending_hero_path", "")
            self._v2_park(getattr(self, "_iw", None))
            self._iw = None
            self.result_data["pending_icon_path"] = getattr(self, "_pending_icon_path", "")
            self._pending_icon_path = ""
            self.result_data["pending_src"] = dict(getattr(self, "_pending_src", None) or {})
            self._pending_src = {}
            self.result_data["banner_zoom"] = self._banner.zoom()
            self.result_data["banner_pos"] = self._banner.pos()
            self.result_data["banner_pos_x"] = self._banner.pos_x()
            self._pending_hero_path = ""
            return
        if not gid:
            return
        self._v2_park(getattr(self, "_iw", None))
        self._iw = None
        self._v2_commit_icon(gid)
        for _k, _v in (getattr(self, "_pending_src", None) or {}).items():
            _set_art_src(gid, _k, _v)
        self._pending_src = {}
        self._v2_park(getattr(self, "_hw", None))
        self._hw = None
        self._v2_park(getattr(self, "_auto_hw", None))
        self._auto_hw = None
        ph = getattr(self, "_pending_hero_path", "")
        old = self.game.get("hero_path") or ""
        con = None
        try:
            con = db_con()
            if ph == "__cleared__":
                if old and old != "-":
                    try:
                        _p = Path(old)
                        if _p.exists() and ART_PATH in _p.parents:
                            _p.unlink()
                    except Exception as e:
                        _NAGOLog.session(f"[warn] hero clear: {e}")
                con.execute("UPDATE games SET hero_path='-' WHERE id=?", (gid,))
            elif ph and Path(ph).exists():
                _slug = slugify(self.name_input.toPlainText().strip()
                                or self.game.get("name") or "game")
                final = ART_PATH / "heroes" / f"{_slug}_{gid}.jpg"
                Path(ph).replace(final)
                if old and old != "-" and Path(old) != final:
                    try:
                        _p = Path(old)
                        if _p.exists() and ART_PATH in _p.parents:
                            _p.unlink()
                    except Exception:
                        pass
                con.execute("UPDATE games SET hero_path=? WHERE id=?", (str(final), gid))
            con.execute("UPDATE games SET banner_zoom=?, banner_pos=?, banner_pos_x=? WHERE id=?",
                        (self._banner.zoom(), self._banner.pos(), self._banner.pos_x(), gid))
            con.commit()
        except Exception as e:
            _NAGOLog.session(f"[warn] banner save failed for game {gid}: {e}")
        finally:
            if con is not None:
                con.close()
        self._pending_hero_path = ""

    def _v2_discard_banner(self):
        self._pending_src = {}
        self._v2_park(getattr(self, "_iw", None))
        self._iw = None
        pi = getattr(self, "_pending_icon_path", "")
        if pi and pi != "__cleared__":
            Path(pi).unlink(missing_ok=True)
        self._pending_icon_path = ""
        self._v2_park(getattr(self, "_hw", None))
        self._hw = None
        self._v2_park(getattr(self, "_auto_hw", None))
        self._auto_hw = None
        ph = getattr(self, "_pending_hero_path", "")
        if ph and ph != "__cleared__":
            Path(ph).unlink(missing_ok=True)
        self._pending_hero_path = ""

    def _open_install_dir(self):
        d = self._install_dir_input.text().strip()
        if not d:
            _exe = (self.game.get("exe_path") or "") if self.game else ""
            d = str(Path(_exe).parent) if _exe and "/" in _exe else ""
        if d and Path(d).is_dir():
            subprocess.Popen(["xdg-open", d])

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, '_stack'):
            self._switch_tab(self._stack.currentIndex())

    def _section_label(self, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setObjectName("cardTitle")
        return lbl

    # ── Playtime editor (right-click on the Playtime stat) ────────────────────
    def _edit_playtime_popup(self, _pos):
        """Compact hours/minutes editor. The result is staged on the dialog
        (self._pt_minutes_staged + dirty flag) and only persisted by
        Save Changes; Cancel here or on the main dialog discards it."""
        dlg = _NAGODialog(self)
        dlg.setWindowTitle("Edit Playtime")
        dlg.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        dlg.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        dlg.setMinimumWidth(240 + dlg._SHADOW * 2)
        _outer = QVBoxLayout(dlg)
        _outer.setContentsMargins(dlg._SHADOW, dlg._SHADOW, dlg._SHADOW, dlg._SHADOW)
        _outer.setSpacing(0)
        _root = QFrame()
        _root.setObjectName("dialogRoot")
        _outer.addWidget(_root)
        lv = QVBoxLayout(_root)
        lv.setContentsMargins(24, 24, 24, 24)
        lv.setSpacing(12)
        t = QLabel("Edit Playtime"); t.setObjectName("dlgTitle"); lv.addWidget(t)
        row = QHBoxLayout()
        row.setSpacing(8)
        h_inp = QLineEdit(str(self._pt_minutes_staged // 60))
        h_inp.setObjectName("dlgInput")
        m_inp = QLineEdit(str(self._pt_minutes_staged % 60))
        m_inp.setObjectName("dlgInput")
        for _inp, _suffix in ((h_inp, "hours"), (m_inp, "minutes")):
            _inp.setAlignment(Qt.AlignmentFlag.AlignRight)
            _inp.setFixedWidth(64)
            row.addWidget(_inp)
            _sl = QLabel(_suffix); _sl.setObjectName("sectionLabel")
            row.addWidget(_sl)
        row.addStretch()
        lv.addLayout(row)
        h_inp.selectAll()
        btns = QHBoxLayout()
        btns.setSpacing(10)
        cancel = QPushButton("  Cancel"); cancel.setObjectName("secondary")
        cancel.setIcon(ph_icon("x", 22))
        cancel.clicked.connect(dlg.reject)
        ok = QPushButton("OK"); ok.setObjectName("primary")
        ok.clicked.connect(dlg.accept)
        m_inp.returnPressed.connect(dlg.accept)
        h_inp.returnPressed.connect(dlg.accept)
        btns.addStretch(); btns.addWidget(cancel); btns.addWidget(ok)
        lv.addLayout(btns)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        # Sanitize: digits only, empty = 0. Minutes over 59 normalize into
        # hours (90m entered -> +1h 30m) rather than erroring.
        _h = int("".join(c for c in h_inp.text() if c.isdigit()) or 0)
        _m = int("".join(c for c in m_inp.text() if c.isdigit()) or 0)
        total = min(_h * 60 + _m, 9_999_999)   # sane ceiling
        if total == self._pt_minutes_staged and not self._playtime_dirty:
            return   # unchanged — don't mark dirty
        self._pt_minutes_staged = total
        self._playtime_dirty = True
        self._pt_stat_widget._val_lbl.setText(format_playtime(total) or "—")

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

        # Count cache for the backup card: root-path str -> version count. Filled
        # async by _bk_kick_count (via `backups --api`, the authoritative source)
        # and invalidated after a backup, so the card doesn't spawn a ludusavi
        # subprocess on every refresh.
        self._bk_counts: dict = {}
        # Full version lists from the same `backups --api` call that feeds the
        # count label, keyed (title, root). The restore flow reuses these
        # instead of issuing an identical query seconds later. Cleared wherever
        # _bk_counts is cleared, so they never outlive their validity.
        self._bk_versions: dict = {}
        self._bk_count_workers: dict = {}

        # Manual / on-exit backup state as two stat tiles. Deliberately the same
        # two QLabel objects as before (_bk_manual_lbl / _bk_auto_lbl) so
        # _bk_flash, _bk_show_status and _refresh_backup_card keep writing to
        # the widgets they already know — only the framing around them changed.
        self._bk_manual_lbl = QLabel("")
        self._bk_manual_lbl.setObjectName("bkInfo")
        self._bk_auto_lbl = QLabel("")
        self._bk_auto_lbl.setObjectName("bkInfo")
        # Timestamps get their own line. Measured: count + date on one line is
        # 169px against a 156px tile at the 409px card width — it clips. The
        # tile is caption / value / timestamp, which is how the mockup drew it
        # anyway, and it keeps both readable instead of eliding one.
        self._bk_manual_sub = QLabel("")
        self._bk_manual_sub.setObjectName("fieldHint")
        self._bk_auto_sub = QLabel("")
        self._bk_auto_sub.setObjectName("fieldHint")

        def _bk_tile(caption: str, value_lbl: QLabel, sub_lbl: QLabel) -> QFrame:
            t = QFrame()
            # Same frame style as the Playtime / Last session stats in the
            # header: filled background, 6px radius, no border. Reusing
            # #statWidget rather than #settingsSection keeps these reading as
            # stats instead of as nested cards.
            t.setObjectName("statWidget")
            t.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
            tv = QVBoxLayout(t)
            tv.setContentsMargins(10, 7, 10, 8)
            tv.setSpacing(1)
            cap = QLabel(caption)
            cap.setObjectName("fieldHint")
            tv.addWidget(cap)
            tv.addWidget(value_lbl)
            tv.addWidget(sub_lbl)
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
        _tiles.addWidget(_bk_tile("Manual", self._bk_manual_lbl,
                                  self._bk_manual_sub), 1)
        _tiles.addWidget(_bk_tile("On exit", self._bk_auto_lbl,
                                  self._bk_auto_sub), 1)
        self._bk_state_stack.addWidget(self._bk_tiles_row)

        # Busy/prompt status — page 2 of the stack.
        self._bk_status = QLabel("")
        self._bk_status.setObjectName("bkInfo")
        self._bk_status.setWordWrap(True)
        self._bk_status.setAlignment(Qt.AlignmentFlag.AlignLeft
                                     | Qt.AlignmentFlag.AlignVCenter)
        self._bk_state_stack.addWidget(self._bk_status)

        self._bk_state_stack.setCurrentWidget(self._bk_tiles_row)
        v.addWidget(self._bk_state_stack)

        # Title-match picker (hidden until needed)
        gt = (self.game.get("game_type") or "").strip()
        if gt in ("proton", "gog"):
            _bk_tip = "Backs up file-based saves only. Registry saves aren't covered yet."
        elif gt == "steam":
            _bk_tip = "Steam Cloud may already cover this — a local copy never hurts."
        else:
            _bk_tip = "Backs up save files found in your Linux home directories."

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
            "On: detect saves with Ludusavi, fall back to manual paths.\n"
            "Off: skip detection and use this game's manual paths directly."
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
            "Back up saves automatically when the game exits.\n"
            "Runs silently, no prompt."
        )
        self._bk_auto_cb.setSwitch("")
        _cb_row.addWidget(self._bk_auto_cb, 1, Qt.AlignmentFlag.AlignVCenter)
        v.addLayout(_cb_row)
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
        self._bk_backup_btn.setIcon(ph_icon("floppy-disk", 18))
        self._bk_backup_btn.setIconSize(QSize(18, 18))
        self._bk_backup_btn.setObjectName("primary")
        self._bk_backup_btn.setStyleSheet(_BK_BTN_CSS)
        self._bk_backup_btn.setMinimumWidth(0)
        self._bk_backup_btn.setToolTip(_bk_tip)
        self._bk_backup_btn.clicked.connect(self._on_backup_now)
        self._bk_restore_btn = QPushButton("  Restore…")
        self._bk_restore_btn.setIcon(ph_icon("arrows-counter-clockwise", 18))
        self._bk_restore_btn.setIconSize(QSize(18, 18))
        self._bk_restore_btn.setObjectName("secondary")
        self._bk_restore_btn.setStyleSheet(_BK_BTN_CSS)
        self._bk_restore_btn.setMinimumWidth(0)
        self._bk_restore_btn.setToolTip("Restores save files from the most recent backup.")
        self._bk_restore_btn.clicked.connect(self._on_restore)
        self._bk_edit_paths_btn = QPushButton("  Save paths")
        self._bk_edit_paths_btn.setIcon(ph_icon("folder-simple", 18))
        self._bk_edit_paths_btn.setIconSize(QSize(18, 18))
        self._bk_edit_paths_btn.setObjectName("secondary")
        self._bk_edit_paths_btn.setStyleSheet(_BK_BTN_CSS)
        self._bk_edit_paths_btn.setMinimumWidth(0)
        self._bk_edit_paths_btn.setToolTip("Edit the manually selected save paths for this game.")
        self._bk_edit_paths_btn.clicked.connect(self._on_edit_manual_paths)
        # Re-run the card's visibility logic when Use Ludusavi is toggled, so the
        # "Set save paths…/Edit paths…" button surfaces the instant the box is
        # unchecked (manual becomes the only mode). Connected AFTER the initial
        # setChecked above, so it never fires during construction. The manifest-
        # miss auto-disable rides the same toggled signal.
        self._bk_use_ludusavi_cb.toggled.connect(lambda _: self._refresh_backup_card())
        # Save paths (sets up where saves are) on the left edge; Back up and
        # Restore (act on them) on the right, so the two jobs read apart.
        # All three one width: the widest label's own.
        _bw = max(b.sizeHint().width() for b in
                  (self._bk_backup_btn, self._bk_restore_btn, self._bk_edit_paths_btn))
        for _b in (self._bk_backup_btn, self._bk_restore_btn, self._bk_edit_paths_btn):
            _b.setFixedWidth(_bw)
        btn_row.addWidget(self._bk_edit_paths_btn)
        btn_row.addStretch(1)
        btn_row.addWidget(self._bk_backup_btn)
        btn_row.addWidget(self._bk_restore_btn)
        v.addLayout(btn_row)

        # Title-match picker (hidden until needed)
        self._bk_match_row = QWidget()
        mr = QHBoxLayout(self._bk_match_row)
        mr.setContentsMargins(0, 0, 0, 0)
        mr.setSpacing(8)
        _ml = QLabel("Match:")
        _ml.setObjectName("fieldHintSm")
        mr.addWidget(_ml)
        self._bk_match_combo = NAGOComboBox()
        self._bk_match_combo.setMinimumWidth(220)
        mr.addWidget(self._bk_match_combo, 1)
        self._bk_match_use = QPushButton("  Use")
        self._bk_match_use.setIcon(ph_icon("check", 18))
        self._bk_match_use.setIconSize(QSize(18, 18))
        self._bk_match_use.setObjectName("secondary")
        self._bk_match_use.clicked.connect(self._on_match_chosen)
        mr.addWidget(self._bk_match_use)
        v.addWidget(self._bk_match_row)
        self._bk_match_row.hide()

        # ── Save locations ────────────────────────────────────────────────
        # Fills the rest of the card. Built empty; the first scan runs when
        # the tab is first shown (_bk_list_ensure), not when the dialog opens.
        v.addSpacing(6)
        _ls = QLabel("SAVE LOCATIONS")
        _ls.setObjectName("sectionLabel")
        v.addWidget(_ls)
        self._bk_list_stack = QStackedWidget()
        self._bk_list = SaveListView()
        self._bk_list.refresh_requested.connect(lambda: self._bk_list_load(force=True))
        self._bk_list_msg = QLabel("")
        self._bk_list_msg.setObjectName("bkInfo")
        self._bk_list_msg.setWordWrap(True)
        self._bk_list_msg.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self._bk_list_stack.addWidget(_WholeRowsBox(self._bk_list, _SaveListDelegate.ROW_H))
        self._bk_list_stack.addWidget(self._bk_list_msg)
        self._bk_list_stack.setCurrentWidget(self._bk_list_msg)
        self._bk_list_stack.setMinimumHeight(120)
        v.addWidget(self._bk_list_stack, 1)
        self._bk_list_key = None        # key of what the list shows now
        self._bk_list_seen = False      # tab shown at least once
        self._bk_list_job = 0           # newest scan; older results are dropped

        frame.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding,
        )
        self._park_lay.addWidget(frame)
        # Tools have no save games — ludusavi looks entries up by name in its
        # GAME manifest, so this card cannot function for a tool. Built-but-
        # hidden (not skipped): the save path reads these widgets.
        if self._entity == "tool":
            frame.setVisible(False)

        self._bk_worker = None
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
            con = db_con()
            row = con.execute(
                "SELECT ludusavi_title, last_backup, backup_location, backup_summary,"
                "       last_auto_backup, auto_backup_summary"
                " FROM games WHERE id=?",
                (gid,)
            ).fetchone()
            con.close()
            if row:
                return tuple(v or "" for v in row)
        except Exception as e:
            _NAGOLog.session(f"[warn] _bk_db_read: {e}")
        return "", "", "", "", "", ""

    def _bk_db_write(self, *, title: str = None, last_backup: str = None,
                     backup_location: str = None, backup_summary: str = None,
                     last_auto_backup: str = None, auto_backup_summary: str = None,
                     use_ludusavi: int = None):
        gid = self.game.get("id")
        if not gid:
            return
        try:
            con = db_con()
            if title is not None:
                con.execute("UPDATE games SET ludusavi_title=? WHERE id=?", (title, gid))
            if last_backup is not None:
                con.execute("UPDATE games SET last_backup=? WHERE id=?", (last_backup, gid))
            if backup_location is not None:
                con.execute("UPDATE games SET backup_location=? WHERE id=?", (backup_location, gid))
            if backup_summary is not None:
                con.execute("UPDATE games SET backup_summary=? WHERE id=?", (backup_summary, gid))
            if last_auto_backup is not None:
                con.execute("UPDATE games SET last_auto_backup=? WHERE id=?", (last_auto_backup, gid))
            if auto_backup_summary is not None:
                con.execute("UPDATE games SET auto_backup_summary=? WHERE id=?", (auto_backup_summary, gid))
            if use_ludusavi is not None:
                con.execute("UPDATE games SET use_ludusavi=? WHERE id=?", (use_ludusavi, gid))
            con.commit()
            con.close()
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
            con = db_con()
            r = con.execute("SELECT ludusavi_title, custom_save_paths, last_played,"
                            " last_backup, last_auto_backup FROM games WHERE id=?",
                            (self.game.get("id"),)).fetchone()
            con.close()
            if r:
                row = tuple(x or "" for x in r)
        except Exception as e:
            _NAGOLog.session(f"[warn] _bk_list_key_now: {e}")
        return (lud, bool(find_ludusavi()) if lud else False,
                self._current_exe_from_ui() or (self.game.get("exe_path") or "")) + row

    def _bk_list_note(self, text: str):
        self._bk_list_msg.setText(text)
        self._bk_list_stack.setCurrentWidget(self._bk_list_msg)

    def _bk_list_show(self, kind: str, payload):
        if kind == "msg":
            self._bk_list_note(payload)
        elif not payload:
            self._bk_list_note("No save files found yet.")
        else:
            exe = self._current_exe_from_ui() or (self.game.get("exe_path") or "")
            inst = (self.game.get("install_dir") or "").strip() or (_find_install_dir(exe) if exe else "")
            self._bk_list.set_rows(payload, inst)
            self._bk_list_stack.setCurrentWidget(self._bk_list.parentWidget())

    def _bk_list_done(self, job: int, key: tuple, kind: str, payload):
        if job != self._bk_list_job:
            return                                  # a newer scan replaced this one
        _SAVE_LIST_CACHE[self.game.get("id")] = (key, kind, payload)
        try:
            self._bk_list_show(kind, payload)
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
            self._bk_list_note("Reading save paths…")
            self._bk_list_start(SaveListWorker(game, manual=paths), job, key)
            return
        if not key[1]:
            self._bk_list_note("Install Ludusavi to see where this game saves.")
            return
        self._bk_list_note("Looking for saves…")
        stored = key[3]
        if stored:
            self._bk_list_start(SaveListWorker(dict(game, ludusavi_title=stored),
                                               titles=[stored]), job, key)
            return
        # No confirmed title yet: the same matching Back up uses, minus its
        # side effects (no picker, no auto-off) — just report what it found.
        fw = LudusaviFindWorker(dict(game, ludusavi_title=""))
        keep = self.__dict__.setdefault("_bk_list_workers", set())
        keep.add(fw)
        fw.resolved.connect(lambda titles, j=job, k=key, g=game: (
            self._bk_list_start(SaveListWorker(g, titles=titles), j, k)
            if j == self._bk_list_job and titles else
            self._bk_list_done(j, k, "rows", [])))
        fw.candidates.connect(lambda _c, j=job, k=key: self._bk_list_done(
            j, k, "msg", "Ludusavi found more than one match for this game. "
                         "Back up once to pick the right one."))
        fw.failed.connect(lambda _m, j=job, k=key: self._bk_list_done(
            j, k, "msg", "Ludusavi doesn't know where this game saves. "
                         "Turn off Use Ludusavi and set save paths instead."))
        fw.finished.connect(lambda w=fw: keep.discard(w))
        fw.start()

    def _refresh_backup_card(self):
        if getattr(self, "_bk_list_seen", False):
            self._bk_list_load()
        installed = bool(find_ludusavi())
        _lud_wanted = (self._bk_use_ludusavi_cb.isChecked()
                       if hasattr(self, "_bk_use_ludusavi_cb") else True)
        # Only a dead end when this game actually uses ludusavi. With "Use
        # Ludusavi" off the backup is a plain copy that needs no binary —
        # _on_backup_now and _on_restore already allow that, but this branch
        # used to grey their buttons out first.
        if not installed and _lud_wanted:
            # State, not an event — say it once in the header pill and let the
            # status line carry the actionable part.
            self._bk_lud_pill.setText("Not installed")
            self._bk_lud_pill.setProperty("pillState", "warn")
            self._bk_lud_pill.style().unpolish(self._bk_lud_pill)
            self._bk_lud_pill.style().polish(self._bk_lud_pill)
            self._bk_lud_pill.setFixedHeight(20)
            self._bk_lud_pill.show()
            self._bk_status.setText("Install Ludusavi from Settings to back up saves.")
            self._bk_state_stack.setCurrentWidget(self._bk_status)
            self._bk_backup_btn.setEnabled(False)
            # A raw-copy backup restores without ludusavi (_on_restore routes
            # it), so keep Restore live when one is on disk.
            _raw = NAGO_MANUAL_BACKUPS / _ludusavi_sanitize_title(
                (self.game.get("name") or "").strip())
            try:
                _raw_ok = _raw.is_dir() and any(_raw.iterdir())
            except OSError:
                _raw_ok = False
            self._bk_restore_btn.setEnabled(_raw_ok)
            if hasattr(self, "_bk_auto_cb"):
                self._bk_auto_cb.setEnabled(False)
            return
        self._bk_lud_pill.hide()
        self._bk_state_stack.setCurrentWidget(self._bk_tiles_row)
        self._bk_backup_btn.setEnabled(True)
        if hasattr(self, "_bk_auto_cb"):
            self._bk_auto_cb.setEnabled(True)

        title, last_manual, _location, manual_summary, last_auto, auto_summary = self._bk_db_read()

        # Check whether each backup folder actually exists on disk.
        def _folder_exists(root: "Path") -> bool:
            if not title:
                return False
            p = root / _ludusavi_sanitize_title(title)
            return p.is_dir() and (p / "mapping.yaml").exists()

        # Disk is the source of truth for "can restore". The DB timestamp
        # (last_manual/last_auto) is only for the date label — and it isn't
        # preserved across delete+reinstall, so gating the button on it wrongly
        # greys out Restore when the backup folder is sitting right there.
        manual_on_disk = _folder_exists(LUDUSAVI_MANUAL_BACKUPS)
        auto_on_disk   = _folder_exists(LUDUSAVI_AUTO_BACKUPS)
        manual_exists = bool(last_manual) and manual_on_disk
        auto_exists   = bool(last_auto)   and auto_on_disk

        # Idle state: the stack goes back to the tiles page. (.hide() on a
        # page would leave the stack showing nothing at all.)
        self._bk_state_stack.setCurrentWidget(self._bk_tiles_row)

        # The tile caption already says "Manual", so the value line drops the
        # prefix it used to carry — that width is what lets count + date share
        # one line inside a ~188px tile. Per-version file/size still lives in
        # the Restore picker, so this never grows with the backup count.
        # Size rides the sub line beside the timestamp: both describe the LAST
        # backup, so they belong together. The count on the value line spans all
        # versions — keeping them on separate lines stops the size reading as if
        # it covered every backup.
        _m_size = self._bk_size_from_summary(manual_summary)
        _a_size = self._bk_size_from_summary(auto_summary)

        if manual_exists:
            _n = self._bk_counts.get(str(LUDUSAVI_MANUAL_BACKUPS))
            self._bk_manual_lbl.setText(
                f"{_n} backup{'s' if _n != 1 else ''}" if _n else "Backed up")
            self._bk_manual_sub.setText(
                f"{last_manual}  ·  {_m_size}" if _m_size else last_manual)
            self._bk_manual_lbl.show()
            self._bk_manual_sub.show()
            self._bk_kick_count(title, LUDUSAVI_MANUAL_BACKUPS)
        elif manual_on_disk:
            # Folder present but no stored date (e.g. after delete+reinstall):
            # still restorable, so say so instead of blanking the tile.
            _n = self._bk_counts.get(str(LUDUSAVI_MANUAL_BACKUPS))
            self._bk_manual_lbl.setText(
                f"{_n} backup{'s' if _n != 1 else ''}" if _n else "Available")
            self._bk_manual_sub.setText("on disk")
            self._bk_manual_lbl.show()
            self._bk_manual_sub.show()
            self._bk_kick_count(title, LUDUSAVI_MANUAL_BACKUPS)
        elif last_manual:
            self._bk_manual_lbl.setText("No backup")
            self._bk_manual_sub.setText("not on disk")
            self._bk_manual_lbl.show()
            self._bk_manual_sub.show()
        else:
            # Tiles are a fixed frame, so the empty state is a word, not a hide.
            self._bk_manual_lbl.setText("None yet")
            self._bk_manual_sub.setText("")
            self._bk_manual_lbl.show()
            self._bk_manual_sub.show()

        if auto_exists:
            _n = self._bk_counts.get(str(LUDUSAVI_AUTO_BACKUPS))
            self._bk_auto_lbl.setText(
                f"{_n} backup{'s' if _n != 1 else ''}" if _n else "Backed up")
            self._bk_auto_sub.setText(
                f"{last_auto}  ·  {_a_size}" if _a_size else last_auto)
            self._bk_auto_lbl.show()
            self._bk_auto_sub.show()
            self._bk_kick_count(title, LUDUSAVI_AUTO_BACKUPS)
        elif auto_on_disk:
            _n = self._bk_counts.get(str(LUDUSAVI_AUTO_BACKUPS))
            self._bk_auto_lbl.setText(
                f"{_n} backup{'s' if _n != 1 else ''}" if _n else "Available")
            self._bk_auto_sub.setText("on disk")
            self._bk_auto_lbl.show()
            self._bk_auto_sub.show()
            self._bk_kick_count(title, LUDUSAVI_AUTO_BACKUPS)
        elif last_auto:
            self._bk_auto_lbl.setText("No backup")
            self._bk_auto_sub.setText("not on disk")
            self._bk_auto_lbl.show()
            self._bk_auto_sub.show()
        else:
            self._bk_auto_lbl.setText("None yet")
            self._bk_auto_sub.setText("")
            self._bk_auto_lbl.show()
            self._bk_auto_sub.show()

        # Restore only makes sense when at least one backup exists on disk.
        _manual_root = NAGO_MANUAL_BACKUPS / _ludusavi_sanitize_title(
            (self.game.get("name") or "").strip()
        )
        _manual_raw_exists = _manual_root.is_dir() and any(_manual_root.iterdir())
        self._bk_restore_btn.setEnabled(manual_on_disk or auto_on_disk or _manual_raw_exists)

        # The manual-paths button stays in the row at all times and is disabled
        # rather than hidden — showing/hiding it made the three-button row
        # re-split its width underneath the user. It's live when manual paths
        # are in play: either some are stored, or Use Ludusavi is off (manual
        # is then the only backup mode and needs paths).
        if hasattr(self, "_bk_edit_paths_btn"):
            has_paths = bool(self._load_custom_paths())
            _lud_on = (self._bk_use_ludusavi_cb.isChecked()
                       if hasattr(self, "_bk_use_ludusavi_cb") else True)
            _paths_live = has_paths or not _lud_on
            self._bk_edit_paths_btn.setEnabled(_paths_live)
            # The label is width-constrained (equal thirds), so it stays
            # constant and the contextual wording lives in the tooltip.
            if _paths_live:
                self._bk_edit_paths_btn.setToolTip(
                    "Edit this game's save paths." if has_paths
                    else "Set this game's save paths."
                )
            else:
                self._bk_edit_paths_btn.setToolTip(
                    "Ludusavi is detecting saves for this game — "
                    "turn it off to set paths manually."
                )

        # Show manual backup status if last backup was manual
        if manual_summary and "manual" in (manual_summary or "").lower():
            self._bk_manual_lbl.setText("Raw copy")
            self._bk_manual_sub.setText(
                f"{last_manual}  ·  {_m_size}" if _m_size else last_manual)
            self._bk_manual_lbl.show()
            self._bk_manual_sub.show()

        # A flash owns the manual tile until its timer expires, so re-assert it
        # last — after every branch above has had its say. Without this, any
        # refresh landing mid-flash reverts the tile to its idle text and the
        # result message vanishes early no matter how long BK_FLASH_MS is.
        # Guarded at the end rather than wrapped around each branch so future
        # refresh paths can't reintroduce the clobber.
        _ft = getattr(self, "_bk_flash_timer", None)
        if _ft is not None and _ft.isActive():
            self._bk_manual_lbl.setText(getattr(self, "_bk_flash_text", ""))
            self._bk_manual_lbl.setStyleSheet(
                f"color: {getattr(self, '_bk_flash_col', '')}; font-weight: 600;")
            self._bk_manual_lbl.show()
            self._bk_manual_sub.hide()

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

    def _bk_kick_count(self, title: str, root):
        """Fetch the version count for one backup root (async, cached).

        Queries `backups --api` once per root and stores the count in
        self._bk_counts, then re-renders the card. Skips if the count is already
        known or a query for that root is in flight, so refreshes don't spawn a
        subprocess each time. Invalidated (key deleted) after a backup."""
        if not title or not find_ludusavi():
            return
        key = str(root)
        if key in self._bk_counts:
            return
        if self._bk_count_workers.get(key) is not None:
            return
        w = LudusaviBackupsListWorker(title, key)
        self._bk_count_workers[key] = w

        def _done(versions, key=key, title=title):
            self._bk_counts[key] = len(versions)
            self._bk_versions[(title, key)] = list(versions)
            self._bk_count_workers[key] = None
            self._refresh_backup_card()

        def _fail(_m, key=key):
            # Leave uncached so a later refresh retries; don't render a count.
            self._bk_count_workers[key] = None

        w.listed.connect(_done)
        w.failed.connect(_fail)
        w.finished.connect(w.deleteLater)
        w.start()

    def _bk_show_status(self, msg: str):
        """Show busy/prompt status in the tiles' slot. Hiding the whole tiles
        row (rather than the two labels inside it) is what keeps the card from
        showing two empty captioned frames while an operation runs. The row is
        restored by _refresh_backup_card."""
        self._bk_status.setText(msg)
        self._bk_state_stack.setCurrentWidget(self._bk_status)

    def _bk_set_busy(self, busy: bool, msg: str = ""):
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

    def _bk_flash(self, text: str, ok: bool = True):
        """Flash the backup-info line green (success) or red (failure) with a
        result summary, replacing it in place for BK_FLASH_MS, then restore the
        real line. Theme-aware."""
        col = _t("#4ade80", "#16a34a") if ok else _t("#f87171", "#dc2626")
        # The flash lands in the manual tile, so the row must be back from
        # whatever _bk_show_status did before the result can be seen.
        self._bk_state_stack.setCurrentWidget(self._bk_tiles_row)
        # The flash message owns the manual tile while it shows, so the
        # timestamp line steps aside rather than sitting under an unrelated
        # result.
        self._bk_manual_sub.hide()
        # Remembered so _refresh_backup_card can re-assert the message: the
        # async count worker fires a refresh a second or two after every
        # backup, which used to overwrite the result while the timer still had
        # seconds to run.
        self._bk_flash_text = text
        self._bk_flash_col  = col
        self._bk_manual_lbl.setText(text)
        self._bk_manual_lbl.setStyleSheet(f"color: {col}; font-weight: 600;")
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
        self._bk_manual_lbl.setStyleSheet("")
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
        # Per-game "Use Ludusavi" toggle (live from the checkbox). When off,
        # skip detection and the install gate entirely — go straight to the
        # manual paths (opens the picker if none are stored yet).
        if hasattr(self, "_bk_use_ludusavi_cb") and not self._bk_use_ludusavi_cb.isChecked():
            _NAGOLog.session(
                f"[backup] Use Ludusavi off for '{self.game.get('name','')}' — manual path"
            )
            live_exe = self._current_exe_from_ui()
            if live_exe:
                self.game = dict(self.game, exe_path=live_exe)
            self._trigger_manual_backup()
            return
        if not LUDUSAVI_BIN.exists() and not shutil.which("ludusavi"):
            NAGOMessageBox.warning(self, "Ludusavi Not Installed",
                "Install Ludusavi first from Settings -> Ludusavi.")
            return
        # Read exe path directly from live UI — reflects unsaved edits.
        live_exe = self._current_exe_from_ui()
        if live_exe:
            self.game = dict(self.game, exe_path=live_exe)
        # Inject stored ludusavi_title from DB into the game dict so
        # LudusaviFindWorker can short-circuit find for confirmed titles.
        stored_title, _, _, _, _, _ = self._bk_db_read()
        game_for_find = dict(self.game, ludusavi_title=stored_title or "")
        self._bk_pending_action = "backup"
        # ── RenPy save-dir resolution ─────────────────────────────────
        if _detect_renpy((self.game.get("exe_path") or "").strip()):
            stored = (self.game.get("renpy_save_dir") or "").strip()
            if stored:
                _NAGOLog.session(f"[ludusavi][find] RenPy save dir (stored): '{stored}'")
            else:
                cands = _find_renpy_save_dir_candidates(self.game)
                if len(cands) == 1:
                    _NAGOLog.session(f"[ludusavi][find] RenPy save dir (scanned): '{cands[0]}'")
                    _renpy_store_save_dir(self.game["id"], cands[0])
                    self.game = dict(self.game, renpy_save_dir=cands[0])
                    game_for_find = dict(game_for_find, renpy_save_dir=cands[0])
                elif len(cands) > 1:
                    _NAGOLog.session(f"[ludusavi][find] RenPy save dir ambiguous: {cands} — showing picker")
                    self._show_renpy_dir_picker(cands)
                    return
                else:
                    _NAGOLog.session(f"[ludusavi][find] RenPy save dir not found — using glob fallback")
        self._bk_set_busy(True, "Matching...")
        self._bk_t0 = time.monotonic()   # for the "no saves" warning
        self._bk_find = LudusaviFindWorker(game_for_find)
        self._bk_find.resolved.connect(self._on_find_resolved_for_backup)
        self._bk_find.candidates.connect(self._on_find_candidates)
        self._bk_find.failed.connect(self._on_find_failed)
        self._bk_find.finished.connect(self._bk_find.deleteLater)
        self._bk_find.start()

    def _on_find_resolved_for_backup(self, titles: list):
        # The find worker hands us a LIST of verified-backable titles. Usually
        # one; occasionally several (same game, multiple manifest entries that
        # each resolve real saves — e.g. base + a special edition with distinct
        # save folders). Back them all up sequentially via a queue.
        if not titles:
            self._on_find_candidates([])
            return
        # Capture whether this was an unambiguous single-title resolution, so
        # _finish_backup_batch knows it may cache the title after a clean backup.
        # Read it now — the worker is deleteLater'd once it finishes.
        self._bk_autocache = bool(getattr(self._bk_find, "autocacheable", False))
        self._bk_queue = list(titles)
        self._bk_results = []   # accumulates per-title summaries
        self._backup_next_in_queue()

    def _backup_next_in_queue(self):
        if not self._bk_queue:
            self._finish_backup_batch()
            return
        title = self._bk_queue.pop(0)
        self._bk_current_title = title
        n_done = len(self._bk_results) + 1
        self._bk_set_busy(True, f"Backing up ({n_done})...")
        self._bk_worker = LudusaviBackupWorker(self.game, title)
        self._bk_worker.progress.connect(lambda m: self._bk_show_status(m))
        self._bk_worker.done.connect(self._on_backup_one_done)
        self._bk_worker.failed.connect(self._on_backup_failed)
        self._bk_worker.finished.connect(self._bk_worker.deleteLater)
        self._bk_worker.start()

    def _on_backup_one_done(self, summary: dict):
        # Record this title's result and move to the next in the queue.
        summary = dict(summary)
        summary.setdefault("resolvedTitle", self._bk_current_title)
        self._bk_results.append(summary)
        self._backup_next_in_queue()

    def _finish_backup_batch(self):
        import datetime as _dt
        results = getattr(self, "_bk_results", [])
        # Keep only titles that actually backed up files.
        good = [r for r in results
                if r.get("processedGames", 0) >= 1 and r.get("fileCount", 0) >= 1]
        if not good:
            _NAGOLog.session(
                f"[ludusavi][backup] no saves found for '{self.game.get('name', '')}'  "
                f"titles tried: {[r.get('resolvedTitle', '') for r in results]}"
            )
            if self._bk_no_saves_ok():
                self._trigger_manual_backup()
            return
        stamp = _fmt_stamp_short(_dt.datetime.now())
        # Persist the primary (first/largest) title as the diagnostic record.
        primary = max(good, key=lambda r: r.get("totalBytes", 0))
        resolved = primary.get("resolvedTitle", "")
        # Auto-cache the resolved title so future backups can use the stored-title
        # shortcut (skip find+verify entirely). Only when BOTH:
        #   • the find step resolved a single title unambiguously (autocacheable), and
        #   • exactly one title actually backed up files (no sibling ambiguity).
        # The manual picker path sets ludusavi_title itself, so we never overwrite
        # a user-confirmed title here. The shortcut self-heals on the next backup
        # if this cached title ever stops resolving saves.
        _cache_title = None
        if getattr(self, "_bk_autocache", False) and len(good) == 1 and resolved:
            _cache_title = resolved
        total_files = sum(r.get("fileCount", 0) for r in good)
        total_mb = sum(r.get("totalBytes", 0) for r in good) / (1024 * 1024)
        if len(good) == 1:
            _summary = f"{total_files} file(s) ({total_mb:.1f} MB)"
        else:
            _summary = f"{len(good)} titles, {total_files} file(s) ({total_mb:.1f} MB)"
        self._bk_db_write(last_backup=stamp, backup_location="",
                          title=_cache_title, backup_summary=_summary)
        _bk_root = getattr(self._bk_worker, "_backup_root", "") if self._bk_worker else ""
        _NAGOLog.session(
            f"[ludusavi][backup] success  game='{self.game.get('name', '')}'  "
            f"title='{primary.get('resolvedTitle', '')}'  "
            f"files={total_files}  size={total_mb:.2f} MB  "
            f"path='{_bk_root or '(default)'}'"
        )
        if _cache_title:
            _NAGOLog.session(f"[ludusavi][backup] cached title for shortcut: '{_cache_title}'")
        # A new backup changes the version count — drop the cache so the refresh
        # below re-queries it.
        self._bk_counts.clear()
        self._bk_versions.clear()
        self._refresh_backup_card()
        if any(r.get("anyFailed") for r in good):
            # ludusavi copied what it could but reported failures (unreadable
            # file, permissions). That used to be shown as a clean success.
            _NAGOLog.session(
                f"[ludusavi][backup] '{self.game.get('name', '')}': ludusavi "
                f"reported some files failed"
            )
            self._bk_flash(f"Backed up, some files failed — {_summary}", ok=False)
        else:
            self._bk_flash(f"Backed up — {_summary}", ok=True)

    def _on_find_candidates(self, titles: list):
        if not titles:
            # Found in the ludusavi database (a miss goes to _on_find_failed),
            # but none of its titles resolved a save on disk.
            _NAGOLog.session(
                f"[backup] '{self.game.get('name','')}' is in the ludusavi DB "
                f"but no saves were found on disk"
            )
            self._bk_set_busy(False)
            if self._bk_no_saves_ok():
                self._trigger_manual_backup()
            return
        self._bk_match_combo.clear()
        for t in titles:
            self._bk_match_combo.addItem(t, userData=t)
        self._bk_show_status("Pick the matching title:")
        self._bk_match_row.show()
        self._bk_backup_btn.setEnabled(True)
        self._bk_restore_btn.setEnabled(False)

    def _show_renpy_dir_picker(self, candidates: list) -> None:
        """Show the match combo pre-loaded with ~/.renpy/ folder candidates."""
        self._renpy_pick_mode = True
        self._bk_match_combo.clear()
        self._bk_match_combo.setEditable(False)
        for c in candidates:
            self._bk_match_combo.addItem(c, userData=c)
        self._bk_show_status("Multiple save folders found — pick the right one:")
        self._bk_match_row.show()
        self._bk_set_busy(False)

    def _on_match_chosen(self):
        # ── RenPy folder picker ───────────────────────────────────────────
        if getattr(self, "_renpy_pick_mode", False):
            self._renpy_pick_mode = False
            folder = (self._bk_match_combo.currentData()
                      or self._bk_match_combo.currentText() or "").strip()
            if not folder:
                return
            self._bk_match_row.hide()
            gid = self.game.get("id")
            if gid:
                _renpy_store_save_dir(gid, folder)
            self.game = dict(self.game, renpy_save_dir=folder)
            # Re-trigger the original action with the resolved dir.
            action = getattr(self, "_bk_pending_action", "backup")
            if action == "restore":
                self._on_restore()
            else:
                self._on_backup_now()
            return
        # ── Ludusavi title picker (existing behaviour) ────────────────────
        title = (self._bk_match_combo.currentData()
                 or self._bk_match_combo.currentText() or "").strip()
        if not title or title.startswith("(no match"):
            return
        self._bk_match_row.hide()
        # Persist the confirmed title so future backups skip find entirely.
        # This is the fix for trilogy false-positives: once the user confirms
        # "The Shell Part II: Purgatorio", NAGO never fuzzy-matches siblings again.
        self._bk_db_write(title=title)
        action = getattr(self, "_bk_pending_action", "backup")
        if action == "restore":
            self._start_restore(title)
        else:
            # Manual pick → single-title backup via the queue path.
            self._bk_queue = [title]
            self._bk_results = []
            self._backup_next_in_queue()

    def _on_find_failed(self, msg: str):
        _NAGOLog.session(
            f"[ludusavi][find] failed for '{self.game.get('name', '')}'  reason: {msg}"
            f" — falling back to manual backup"
        )
        # Genuine manifest-miss (case #1): ludusavi has no entry for this game,
        # so it can never resolve saves no matter how many times we run. Auto-
        # disable the per-game "Use Ludusavi" toggle once — visible checkbox
        # flip + immediate DB write — so future manual clicks AND auto-exit
        # backups skip the wasted find and go straight to manual. NOT done for
        # exception/timeout failures: find_miss stays False on those, so a
        # transient ludusavi error never flips the toggle.
        if (getattr(self._bk_find, "find_miss", False)
                and hasattr(self, "_bk_use_ludusavi_cb")
                and self._bk_use_ludusavi_cb.isChecked()):
            self._bk_use_ludusavi_cb.setChecked(False)
            self.game = dict(self.game, use_ludusavi=0)
            self._bk_db_write(use_ludusavi=0)
            _NAGOLog.session(
                f"[backup] '{self.game.get('name','')}' has no ludusavi manifest "
                f"entry — auto-disabled Use Ludusavi (switched to manual)"
            )
        self._bk_set_busy(False)
        self._trigger_manual_backup()

    # ── Manual raw-copy backup ────────────────────────────────────────────────

    def _load_custom_paths(self) -> list:
        """Read stored custom_save_paths from DB. Returns [] on missing/empty."""
        raw = (self.game.get("custom_save_paths") or "").strip()
        if not raw:
            gid = self.game.get("id")
            if gid:
                try:
                    con = db_con()
                    row = con.execute(
                        "SELECT custom_save_paths FROM games WHERE id=?", (gid,)
                    ).fetchone()
                    con.close()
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

    def _save_custom_paths(self, paths: list):
        """Persist custom_save_paths to DB and update the in-memory game dict."""
        payload = json.dumps(paths, ensure_ascii=False)
        gid = self.game.get("id")
        if gid:
            try:
                con = db_con()
                con.execute(
                    "UPDATE games SET custom_save_paths=? WHERE id=?", (payload, gid)
                )
                con.commit()
                con.close()
            except Exception as e:
                _NAGOLog.session(f"[manual-backup] failed to save custom paths: {e}")
        self.game = dict(self.game, custom_save_paths=payload)

    def _bk_no_saves_ok(self) -> bool:
        """The game is in the ludusavi database but none of its saves are on
        disk — say so before falling back to the manual paths, instead of
        quietly copying whatever they hold (an emptied folder, after saves
        were deleted). True = go on with the manual backup."""
        _s = max(0.0, time.monotonic() - getattr(self, "_bk_t0", time.monotonic()))
        _took = (f"{_s:.1f} s" if _s < 10 else f"{int(_s)} s" if _s < 60
                 else f"{int(_s // 60)} min {int(_s % 60)} s")
        _name = (self.game.get("name") or "").strip() or "This game"
        _NAGOLog.session(f"[backup] '{_name}': in the ludusavi DB ({_took}), "
                         "no saves on disk — asking before a manual backup")
        dlg = NAGOMessageBox(
            "warning", "No saves found",
            f"{_name} was found in the Ludusavi database in {_took}, "
            "but no saves were found on disk.",
            self, buttons=("Back up manually", "Cancel"), default_button="Cancel")
        dlg.exec()
        if dlg.result_label() == "Back up manually":
            return True
        self._bk_set_busy(False)
        self._refresh_backup_card()
        return False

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
        self._save_custom_paths(paths)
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
        self._manual_worker.done.connect(self._on_manual_backup_done)
        self._manual_worker.failed.connect(self._on_manual_backup_failed)
        self._manual_worker.finished.connect(self._manual_worker.deleteLater)
        self._manual_worker.start()

    def _on_manual_backup_done(self, result: dict):
        import datetime as _dt
        fc   = result.get("fileCount", 0)
        mb   = result.get("totalBytes", 0) / (1024 * 1024)
        stamp = result.get("stamp", _fmt_stamp_short(_dt.datetime.now()))
        summary = f"{fc} file(s) ({mb:.1f} MB) — manual"
        _NAGOLog.session(
            f"[manual-backup] done  game='{self.game.get('name','')}'"
            f"  files={fc}  size={mb:.2f} MB  dest='{result.get('dest','')}'"
        )
        self._bk_db_write(last_backup=stamp, backup_location="manual",
                          backup_summary=summary)
        self._refresh_backup_card()
        self._bk_flash(f"Backed up — {fc} file(s) ({mb:.1f} MB)", ok=True)

    def _on_manual_backup_failed(self, msg: str):
        _NAGOLog.session(
            f"[manual-backup] failed  game='{self.game.get('name','')}'"
            f"  reason={msg}"
        )
        self._refresh_backup_card()
        self._bk_flash("Backup failed", ok=False)
        NAGOMessageBox.warning(self, "Manual Backup Failed", msg)

    def _on_edit_manual_paths(self):
        """Open ManualPathsDialog to let the user update stored paths."""
        self._open_manual_paths_dialog(after_accept="edit")

    # ── Manual restore (raw-copy reverse) ─────────────────────────────────────

    def _restore_manual(self):
        """Restore a manual raw-copy backup, prompting on file conflicts with
        age info so the user can see which copy is newer before overwriting."""
        import datetime as _dt
        paths = self._load_custom_paths()
        if not paths:
            NAGOMessageBox.warning(self, "No Saved Paths",
                "No save paths are stored for this game.")
            return
        title = (self.game.get("name") or "").strip()
        safe  = _ludusavi_sanitize_title(title)
        src_root = NAGO_MANUAL_BACKUPS / safe

        # Build a conflict report: live files that already exist and would be
        # overwritten, with backup vs live modification times.
        def _newest_mtime(p: "Path") -> float:
            if p.is_dir():
                times = [f.stat().st_mtime for f in p.rglob("*") if f.is_file()]
                return max(times) if times else 0.0
            try:
                return p.stat().st_mtime
            except Exception:
                return 0.0

        conflicts = []
        for orig in paths:
            orig_path   = Path(orig)
            backup_item = src_root / orig_path.name
            if not backup_item.exists():
                continue
            if orig_path.exists():
                conflicts.append((
                    orig_path.name,
                    _newest_mtime(backup_item),
                    _newest_mtime(orig_path),
                ))

        if conflicts:
            def _fmt(ts: float) -> str:
                if ts <= 0:
                    return "unknown"
                return _dt.datetime.fromtimestamp(ts).strftime("%d-%m-%Y %H:%M")
            lines = []
            for name, bk_ts, live_ts in conflicts:
                if bk_ts > live_ts:
                    rel = "backup is newer"
                elif live_ts > bk_ts:
                    rel = "current is newer"
                else:
                    rel = "same age"
                lines.append(
                    f"• {name}\n"
                    f"     backup:  {_fmt(bk_ts)}\n"
                    f"     current: {_fmt(live_ts)}   ({rel})"
                )
            body = (
                f"These files already exist and will be overwritten when "
                f"restoring \"{title}\":\n\n"
                + "\n".join(lines)
                + "\n\nOverwrite current saves with the backup?"
            )
            if NAGOMessageBox.question(self, "Restore Saves", body) \
                    != QMessageBox.StandardButton.Yes:
                return
        # No conflicts: nothing would be overwritten, so restore silently
        # without prompting.

        self._bk_set_busy(True, "Restoring (manual)...")
        self._manual_restore_worker = ManualRestoreWorker(self.game, paths)
        self._manual_restore_worker.done.connect(self._on_manual_restore_done)
        self._manual_restore_worker.failed.connect(self._on_manual_restore_failed)
        self._manual_restore_worker.finished.connect(
            self._manual_restore_worker.deleteLater
        )
        self._manual_restore_worker.start()

    def _on_manual_restore_done(self, result: dict):
        _SAVE_LIST_CACHE.pop(self.game.get("id"), None)
        self._bk_list_key = None
        n = result.get("restored", 0)
        _NAGOLog.session(
            f"[manual-restore] done  game='{self.game.get('name','')}'  files={n}"
        )
        self._refresh_backup_card()
        self._bk_flash(f"Restored {n} file(s)", ok=True)

    def _on_manual_restore_failed(self, msg: str):
        _NAGOLog.session(
            f"[manual-restore] failed  game='{self.game.get('name','')}'  reason={msg}"
        )
        self._refresh_backup_card()
        self._bk_flash("Restore failed", ok=False)
        NAGOMessageBox.warning(self, "Restore Failed", msg)

    def _on_backup_failed(self, msg: str):
        _NAGOLog.session(
            f"[ludusavi][backup] failed for '{self.game.get('name', '')}'  reason: {msg}"
        )
        self._refresh_backup_card()
        self._bk_flash("Backup failed", ok=False)
        NAGOMessageBox.warning(self, "Backup Failed", msg)

    # -- Restore flow ---------------------------------------------------------
    # Also runs find first -- same reasoning as backup.

    def _on_restore(self):
        # ── Manual backup restore (raw-copy) ──────────────────────────────
        # If a manual backup exists on disk for this game, restore from it.
        # This runs BEFORE the ludusavi gate so manual-only games aren't
        # blocked when ludusavi isn't installed. If a ludusavi backup also
        # exists, prefer whichever the last backup was (backup_location).
        _bk_location = ""
        try:
            _, _, _bk_location, _, _, _ = self._bk_db_read()
        except Exception:
            _bk_location = ""
        _manual_root = NAGO_MANUAL_BACKUPS / _ludusavi_sanitize_title(
            (self.game.get("name") or "").strip()
        )
        _manual_backup_exists = _manual_root.is_dir() and any(_manual_root.iterdir())
        if _manual_backup_exists and (_bk_location == "manual" or
                                      not (LUDUSAVI_BIN.exists() or shutil.which("ludusavi"))):
            self._restore_manual()
            return

        if not LUDUSAVI_BIN.exists() and not shutil.which("ludusavi"):
            NAGOMessageBox.warning(self, "Ludusavi Not Installed",
                "Install Ludusavi first from Settings -> Ludusavi.")
            return
        stored_title, last_manual, _, manual_summary, last_auto, auto_summary = self._bk_db_read()

        def _folder_exists(root) -> bool:
            if not stored_title:
                return False
            p = root / _ludusavi_sanitize_title(stored_title)
            return p.is_dir() and (p / "mapping.yaml").exists()

        manual_exists = _folder_exists(LUDUSAVI_MANUAL_BACKUPS)
        auto_exists   = _folder_exists(LUDUSAVI_AUTO_BACKUPS)

        if not manual_exists and not auto_exists:
            NAGOMessageBox.warning(self, "No Backup Found",
                "No backup files were found on disk for this game.")
            return

        if manual_exists and auto_exists:
            chosen = self._pick_restore_source(
                last_manual, manual_summary, last_auto, auto_summary
            )
            if chosen is None:
                return
            self._bk_restore_root = str(LUDUSAVI_MANUAL_BACKUPS if chosen == "manual"
                                        else LUDUSAVI_AUTO_BACKUPS)
            # The source picker (manual/auto) is itself a deliberate confirm, so
            # the downstream single-version prompt is suppressed for this path.
            self._rs_source_confirmed = True
        else:
            source = "manual" if manual_exists else "auto"
            self._bk_restore_root = str(LUDUSAVI_MANUAL_BACKUPS if source == "manual"
                                        else LUDUSAVI_AUTO_BACKUPS)
            # No confirm here anymore. Restore is gated by exactly one dialog:
            # the version picker when there are 2+ versions, or a single-version
            # confirm downstream when there aren't. The old Yes/No fired BEFORE
            # the picker, double-prompting every multi-version restore.
            self._rs_source_confirmed = False

        live_exe = self._current_exe_from_ui()
        if live_exe:
            self.game = dict(self.game, exe_path=live_exe)
        self._bk_pending_action = "restore"
        # ── RenPy save-dir resolution ─────────────────────────────────
        if _detect_renpy((self.game.get("exe_path") or "").strip()):
            stored = (self.game.get("renpy_save_dir") or "").strip()
            if not stored:
                cands = _find_renpy_save_dir_candidates(self.game)
                if len(cands) == 1:
                    _renpy_store_save_dir(self.game["id"], cands[0])
                    self.game = dict(self.game, renpy_save_dir=cands[0])
                elif len(cands) > 1:
                    self._show_renpy_dir_picker(cands)
                    return
        # No find step. Reaching this line means stored_title is set and its
        # backup folder is on disk (checked above) — that title IS the backup,
        # there is nothing to resolve. The find that used to run here asks
        # "do saves exist right now?", which is NO in the very case a restore
        # is for (fresh prefix, reinstall, wiped saves): it then cleared the
        # stored title and dropped into the manual *backup* fallback, opening
        # the "Back up now" path picker from a Restore click.
        self._bk_set_busy(True, "Reading versions...")
        self._on_find_resolved_for_restore([stored_title])

    def _pick_restore_source(self, last_manual: str, manual_summary: str,
                              last_auto: str, auto_summary: str) -> "str | None":
        """Show a picker dialog; return 'manual', 'auto', or None (cancelled)."""
        import datetime as _dt

        def _parse_stamp(s: str):
            try:
                d, t = s.split(" ")
                day, mon, year = d.split("-")
                h, m = t.split(":")
                _MONTHS = {"Jan":1,"Feb":2,"Mar":3,"Apr":4,"May":5,"Jun":6,
                           "Jul":7,"Aug":8,"Sep":9,"Oct":10,"Nov":11,"Dec":12}
                return _dt.datetime(int(year), _MONTHS[mon], int(day), int(h), int(m))
            except Exception:
                return _dt.datetime.min

        suggest_manual = _parse_stamp(last_manual) >= _parse_stamp(last_auto)

        dlg = QDialog(self)
        dlg.setWindowTitle("Restore Saves")
        dlg.setWindowFlags(dlg.windowFlags() & ~Qt.WindowType.WindowContextHelpButtonHint)
        lay = QVBoxLayout(dlg)
        lay.setSpacing(12)
        lay.setContentsMargins(20, 20, 20, 20)

        lay.addWidget(QLabel(f"<b>Restore saves for <i>{self.game.get('name', '')}</i></b>"))
        lay.addWidget(QLabel("Choose which backup to restore from:"))

        manual_info = f"{last_manual}  ·  {manual_summary}" if manual_summary else last_manual
        auto_info   = f"{last_auto}  ·  {auto_summary}"     if auto_summary   else last_auto

        rb_manual = QRadioButton(f"Manual    {manual_info}")
        rb_auto   = QRadioButton(f"Auto        {auto_info}")
        rb_manual.setChecked(suggest_manual)
        rb_auto.setChecked(not suggest_manual)

        lay.addWidget(rb_manual)
        lay.addWidget(rb_auto)

        btn_row = QHBoxLayout()
        btn_cancel  = QPushButton("Cancel")
        btn_restore = QPushButton("Restore")
        btn_restore.setObjectName("primary")
        btn_cancel.clicked.connect(dlg.reject)
        btn_restore.clicked.connect(dlg.accept)
        btn_row.addStretch()
        btn_row.addWidget(btn_cancel)
        btn_row.addWidget(btn_restore)
        lay.addLayout(btn_row)

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        return "manual" if rb_manual.isChecked() else "auto"

    def _on_find_resolved_for_restore(self, titles: list):
        # Restore every verified title (mirrors backup). Sequential queue.
        if not titles:
            self._on_find_candidates([])
            return
        self._rs_queue = list(titles)
        self._rs_results = []
        self._restore_next_in_queue()

    def _restore_next_in_queue(self):
        if not self._rs_queue:
            self._finish_restore_batch()
            return
        title = self._rs_queue.pop(0)
        self._rs_current_title = title
        # Query this title's versioned backups in the chosen root FIRST. With 2+
        # versions we show the picker; with 0/1 we restore latest as before.
        # The list call may fail (e.g. `backups --path` unsupported) → degrade
        # to the prior latest-restore behavior, never a broken picker.
        root = getattr(self, "_bk_restore_root", "")
        # The backup card already ran this exact query to render its count
        # label. Reuse that result rather than spawning an identical ~600ms
        # subprocess. Cache is cleared on every backup, so a stale list can't
        # survive a change to the backup set.
        _cached = getattr(self, "_bk_versions", {}).get((title, root))
        if _cached is not None:
            self._on_restore_versions_listed(list(_cached))
            return
        self._bk_set_busy(True, "Reading versions...")
        self._rs_list_worker = LudusaviBackupsListWorker(title, root)
        self._rs_list_worker.listed.connect(self._on_restore_versions_listed)
        self._rs_list_worker.failed.connect(lambda _m: self._rs_proceed(""))
        self._rs_list_worker.finished.connect(self._rs_list_worker.deleteLater)
        self._rs_list_worker.start()

    def _on_restore_versions_listed(self, versions: list):
        # Probe what this restore would actually overwrite before deciding
        # whether to ask anything. The confirm used to fire unconditionally,
        # which is simply false in the common post-reinstall case (fresh prefix,
        # no save files, nothing to clobber). Async — it shells out to ludusavi.
        # Probes with the default backup: whether a target file EXISTS is
        # version-independent, which is what the warning is about.
        self._rs_versions = list(versions)
        title = getattr(self, "_rs_current_title", "")
        if not title:
            self._restore_next_in_queue()
            return
        self._bk_set_busy(True, "Checking saves...")
        self._rs_probe_worker = LudusaviRestorePreviewWorker(
            self.game, title, restore_root=getattr(self, "_bk_restore_root", "")
        )
        self._rs_probe_worker.probed.connect(self._on_restore_probed)
        self._rs_probe_worker.finished.connect(self._rs_probe_worker.deleteLater)
        self._rs_probe_worker.start()

    def _on_restore_probed(self, n_overwrite: int, n_total: int, ctx: dict = None):
        """Gate the restore confirm on the overwrite probe.

        n_overwrite < 0 → inconclusive (no preview / ludusavi error): ask
        exactly as before. 0 with files resolved → nothing gets clobbered, so
        no dialog at all. > 0 → ask, with the real count instead of a blanket
        warning."""
        # Stash the probe's plan so _rs_proceed can hand it to the restore
        # worker instead of paying for an identical preview a second time.
        self._rs_probe_ctx = dict(ctx) if ctx else {}
        versions = getattr(self, "_rs_versions", [])
        title    = getattr(self, "_rs_current_title", "")
        if len(versions) >= 2:
            root = getattr(self, "_bk_restore_root", "")
            dlg = RestoreVersionPickerDialog(
                self, self.game.get("name", ""), title, root, versions,
                overwrite_count=n_overwrite,
            )
            if dlg.exec() != QDialog.DialogCode.Accepted:
                # Cancelled this title — skip it and continue the batch.
                self._restore_next_in_queue()
                return
            self._rs_proceed(dlg.chosen_backup_id())
            return
        # 0 or 1 version → no picker. This is the ONLY place the overwrite is
        # confirmed for those cases, unless the source picker already confirmed
        # it (both-roots path). Restores the latest as before.
        if n_overwrite == 0:
            # Probe resolved files and none of them exist at the target — there
            # is nothing to warn about, so don't interrupt.
            self._rs_proceed("")
            return
        if not getattr(self, "_rs_source_confirmed", False):
            if n_overwrite > 0:
                _msg = (f"Restore \"{self.game.get('name', '')}\" saves?\n\n"
                        f"This replaces {n_overwrite} existing save file(s).")
            else:
                _msg = (f"Restore \"{self.game.get('name', '')}\" saves?\n\n"
                        f"This overwrites current save files.")
            if NAGOMessageBox.question(
                self, "Restore Saves", _msg
            ) != QMessageBox.StandardButton.Yes:
                self._restore_next_in_queue()   # declined — skip this title
                return
            # Don't re-ask for later titles in the same batch.
            self._rs_source_confirmed = True
        self._rs_proceed("")

    def _rs_proceed(self, backup_id: str):
        title = getattr(self, "_rs_current_title", "")
        if not title:
            self._restore_next_in_queue()
            return
        n_done = len(self._rs_results) + 1
        self._bk_set_busy(True, f"Restoring ({n_done})...")
        # Only hand the cached plan over for the version the probe actually
        # looked at (it probes the default/latest). Picking a different version
        # invalidates it, so the worker re-probes.
        _ctx = getattr(self, "_rs_probe_ctx", {}) or {}
        if backup_id and _ctx.get("backup_id", "") != backup_id:
            # The probe ran with no --backup, i.e. against the latest. When the
            # version picked IS the latest, that plan describes this exact
            # restore, so relabel it rather than paying for an identical probe.
            # Versions arrive newest-first from LudusaviBackupsListWorker.
            _versions = getattr(self, "_rs_versions", []) or []
            _latest = ""
            if _versions and isinstance(_versions[0], dict):
                _latest = str(_versions[0].get("name") or "")
            if _latest and backup_id == _latest:
                _ctx = dict(_ctx, backup_id=backup_id)
            else:
                _ctx = {}
        self._bk_worker = LudusaviRestoreWorker(
            self.game, title,
            restore_root=getattr(self, "_bk_restore_root", ""),
            backup_id=backup_id,
            probe_ctx=_ctx,
        )
        self._bk_worker.progress.connect(lambda m: self._bk_show_status(m))
        self._bk_worker.done.connect(self._on_restore_one_done)
        self._bk_worker.failed.connect(self._on_restore_failed)
        self._bk_worker.finished.connect(self._bk_worker.deleteLater)
        self._bk_worker.start()

    def _on_restore_one_done(self, summary: dict):
        self._rs_results.append(dict(summary))
        self._restore_next_in_queue()

    def _start_restore(self, title: str):
        # Manual-pick path → single-title restore via the queue.
        self._rs_queue = [title]
        self._rs_results = []
        self._restore_next_in_queue()

    def _finish_restore_batch(self):
        results = getattr(self, "_rs_results", [])
        _SAVE_LIST_CACHE.pop(self.game.get("id"), None)   # files changed, key didn't
        self._bk_list_key = None
        self._refresh_backup_card()
        if not results:
            # No restore actually ran — every resolved title was cancelled at the
            # picker or the confirm. Cancelling isn't a failure, so no red flash.
            return
        good = [r for r in results if r.get("processedGames", 0) >= 1]
        if not good:
            self._bk_flash("Nothing restored — no backup data found", ok=False)
            return
        total_mb = sum(r.get("totalBytes", 0) for r in good) / (1024 * 1024)
        total_files = sum(r.get("fileCount", 0) for r in good)
        if any(r.get("anyFailed") for r in good):
            _NAGOLog.session(
                f"[ludusavi][restore] '{self.game.get('name', '')}': ludusavi "
                f"reported some files failed"
            )
            self._bk_flash(f"Restored {total_files} file(s), some failed", ok=False)
        else:
            self._bk_flash(f"Restored {total_files} file(s) ({total_mb:.1f} MB)", ok=True)

    def _on_restore_failed(self, msg: str):
        _NAGOLog.session(
            f"[ludusavi][restore] failed for '{self.game.get('name', '')}'  reason: {msg}"
        )
        self._refresh_backup_card()
        self._bk_flash("Restore failed", ok=False)
        NAGOMessageBox.warning(self, "Restore Failed", msg)

    def _open_art_picker(self):
        """Game art window: cover, hero and icon together. Nothing is written
        until this dialog is saved — picks become pending like before."""
        from .art_dialogs import _art_src_of, ArtPickerDialog  # late import: art_dialogs imports this module
        key = self.config.get("sgdb_key", "").strip().strip('"').strip("'")
        name = self.name_input.toPlainText().strip() or (self.game or {}).get("name", "")
        g = self.game or {}
        pc = self._pending_cover_path
        cover = "" if pc == "__cleared__" else (pc or g.get("cover_path") or "")
        ph = getattr(self, "_pending_hero_path", "")
        hero = "" if ph == "__cleared__" else (ph or g.get("hero_path") or "")
        current = {"cover": cover if cover and Path(cover).exists() else "",
                   "hero": hero if hero and hero != "-" and Path(hero).exists() else "",
                   "icon": self._current_icon()}
        psrc = getattr(self, "_pending_src", {})
        srcs = {k: psrc.get(k, g.get(f"{k}_src") or "") for k in ("cover", "hero", "icon")}
        dlg = ArtPickerDialog(key, name, current, self, current_src=srcs,
                              icons=self._entity != "tool")
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        ch = dlg.choice()
        if not hasattr(self, "_pending_src"):
            self._pending_src = {}
        for k in ("cover", "hero", "icon"):
            v = _art_src_of(ch.get(k))
            if v is not None:
                self._pending_src[k] = v
        self._apply_cover_choice(ch.get("cover"))
        self._apply_hero_choice(ch.get("hero"), name or "game")
        self._apply_icon_choice(ch.get("icon"), name or "game")
        if not self.name_input.toPlainText().strip():
            picked = dlg.search_input.text().strip()
            if picked:
                self.name_input.setPlainText(picked)

    def _apply_cover_choice(self, sel):
        if not sel:
            return
        if sel[0] == "clear":
            self._on_cover_cleared()
        elif sel[0] == "local":
            self._on_cover_picked_local(sel[1])
        elif sel[0] == "url":
            self._on_cover_picked_url(sel[1])


    def _teardown_cover_worker(self):
        """Detach any in-flight cover-download worker from this dialog.

        Disconnects the dialog's slots so a late-finishing download can't call
        into a dialog that's closing, and — if the worker is still running its
        blocking request — parks it in the module keepalive set so it isn't
        garbage-collected mid-thread (which would crash on SIP cleanup). The
        worker self-evicts and self-deletes when it finishes."""
        dw = self._dw
        self._dw = None
        if dw is None:
            return
        try:
            running = dw.isRunning()
        except RuntimeError:
            return  # underlying C++ object already gone (normal finish path)
        for _sig in (dw.cover_downloaded, dw.error, dw.finished):
            try:
                _sig.disconnect()
            except (TypeError, RuntimeError):
                pass
        if running:
            _DETACHED_COVER_WORKERS.add(dw)
            dw.finished.connect(lambda: _DETACHED_COVER_WORKERS.discard(dw))
            dw.finished.connect(dw.deleteLater)
        else:
            dw.deleteLater()

    def _on_cover_picked_url(self, url: str):
        """Download cover — only called after user clicks Save in picker."""
        name = self.game.get("name") or self.name_input.toPlainText().strip() or "game"
        # Detach any previous worker (parks it if still running) before starting a new one.
        self._teardown_cover_worker()
        self._dw = SGDBWorker(self.config.get("sgdb_key", ""))
        self._dw.cover_downloaded.connect(self._on_cover_downloaded)
        self._dw.error.connect(lambda e: NAGOMessageBox.warning(self, "Cover error", e))
        self._dw.finished.connect(self._dw.deleteLater)
        self._dw.download_cover(url, 0, name)

    def _on_cover_downloaded(self, gid: int, path: str):
        """Cover downloaded — hold as pending, never write to DB yet."""
        if (self._pending_cover_path
                and self._pending_cover_path != "__cleared__"
                and self._pending_cover_path != path):
            if Path(self._pending_cover_path).exists():
                Path(self._pending_cover_path).unlink(missing_ok=True)
        self._pending_cover_path = path
        self._refresh_header_cover(path)

    def _on_cover_picked_local(self, path: str):
        """Copy a local image as pending cover, refresh header thumbnail."""
        try:
            ART_PATH.mkdir(parents=True, exist_ok=True)
            name = self.game.get("name") or self.name_input.toPlainText().strip() or "game"
            slug = slugify(name)
            # Use _0 suffix so we never overwrite the existing cover (which uses real id)
            dest = ART_PATH / f"{slug}_0.png"
            # Clean up the previously pending cover FIRST, and never delete the file
            # we're about to write: picking a local cover twice for the same game
            # resolves to the same dest, so unlinking after the save would wipe it.
            _old = self._pending_cover_path
            if _old and _old != "__cleared__" and Path(_old) != dest:
                Path(_old).unlink(missing_ok=True)
            img  = _pil_image().open(path).convert("RGBA")
            img.save(str(dest), "PNG")
            self._pending_cover_path = str(dest)
            self._refresh_header_cover(str(dest))
        except Exception as e:
            NAGOMessageBox.warning(self, "Cover error", str(e))

    def _on_cover_cleared(self):
        """Mark cover as cleared — applied to DB only on Save."""
        if self._pending_cover_path and Path(self._pending_cover_path).exists():
            Path(self._pending_cover_path).unlink(missing_ok=True)
        self._pending_cover_path = "__cleared__"
        self._v2_refresh_banner()

    def _refresh_header_cover(self, path: str):
        """Re-render the banner after a cover change."""
        self._v2_refresh_banner()

    def _upscale_crop_value(self) -> str:
        """The four crop fields as the stored "top,bottom,left,right" text;
        "" when every side is 0 or empty."""
        vals = []
        for _e in self._upscale_crop_edits:
            try:
                vals.append(max(0, int(_e.text().strip() or 0)))
            except ValueError:
                vals.append(0)
        return ",".join(str(v) for v in vals) if any(vals) else ""

    def _sync_upscale_conflicts(self):
        """Keep Wayland and HDR checkboxes consistent with the runner and AI upscaling.

        When AI upscaling is on, the upscaler forces XWayland (PROTON_ENABLE_WAYLAND=0),
        so neither Wayland nor HDR can be active. Both checkboxes are forced off and
        disabled. The user's HDR preference is stashed and restored when upscaling is
        switched off, same as the existing Wayland stash."""
        kind  = self.type_combo.currentData()
        is_pg = kind in ("proton", "gog")
        upscaling = bool(getattr(self, "_upscale_cb", None) and self._upscale_cb.isChecked())
        cb = self._use_wayland_cb
        if is_pg and upscaling:
            # Wayland checkbox — force off, disabled
            cb.blockSignals(True)
            cb.setChecked(False)
            cb.blockSignals(False)
            cb.setEnabled(False)
            cb.setToolTip(
                "Disabled while AI upscaling is on —\n"
                "the upscaler forces XWayland (PROTON_ENABLE_WAYLAND=0)\n"
                "so it can capture the game window."
            )
            # HDR checkbox — force off, disabled (HDR requires Wayland)
            if hasattr(self, "_hdr_cb"):
                if not hasattr(self, "_hdr_user_pref"):
                    self._hdr_user_pref = self._hdr_cb.isChecked()
                self._hdr_cb.blockSignals(True)
                self._hdr_cb.setChecked(False)
                self._hdr_cb.blockSignals(False)
                self._hdr_cb.setEnabled(False)
                self._hdr_cb.setToolTip(
                    "Disabled while AI upscaling is on —\n"
                    "HDR requires PROTON_ENABLE_WAYLAND=1 which conflicts\n"
                    "with the upscaler's XWayland requirement."
                )
            # Gamescope checkbox — force off, disabled (gamescope owns compositor, conflicts with upscaler)
            if hasattr(self, "_gamescope_cb"):
                if not hasattr(self, "_gamescope_user_pref"):
                    self._gamescope_user_pref = self._gamescope_cb.isChecked()
                self._gamescope_cb.blockSignals(True)
                self._gamescope_cb.setChecked(False)
                self._gamescope_cb.blockSignals(False)
                self._gamescope_cb.setEnabled(False)
                # Pick the more useful tooltip: if the binary is missing,
                # that's the fundamental blocker the user needs to know about.
                # "Disabled while AI upscaling is on" only tells half the story.
                if not shutil.which("gamescope"):
                    self._gamescope_cb.setToolTip(
                        "Gamescope is not installed.\n"
                        "Install via:  dnf install gamescope\n"
                        "Then reopen this dialog."
                    )
                else:
                    self._gamescope_cb.setToolTip(
                        "Disabled while AI upscaling is on —\n"
                        "gamescope creates its own compositor which prevents\n"
                        "the upscaler from capturing the game window."
                    )
        else:
            cb.setEnabled(is_pg)
            cb.setToolTip(
                "Sets PROTON_ENABLE_WAYLAND=1 — use the native Wayland backend\ninstead of X11/XWayland"
            )
            if is_pg:
                cb.blockSignals(True)
                cb.setChecked(bool(self._wayland_user_pref))
                cb.blockSignals(False)
            # HDR requires PROTON_ENABLE_WAYLAND=1 — force wayland ON and
            # disable the checkbox so the user can't accidentally uncheck it.
            # Exception: when gamescope is also on, gamescope owns the HDR
            # pipeline (DXVK_HDR=1 only) and PROTON_ENABLE_WAYLAND is not
            # injected, so no Wayland forcing is needed.
            _hdr_on = bool(getattr(self, "_hdr_cb",      None) and self._hdr_cb.isChecked())
            _gs_on  = bool(getattr(self, "_gamescope_cb", None) and self._gamescope_cb.isChecked())
            if is_pg and _hdr_on and not _gs_on:
                cb.blockSignals(True)
                cb.setChecked(True)
                cb.blockSignals(False)
                cb.setEnabled(False)
                cb.setToolTip(
                    "Forced on by HDR — PROTON_ENABLE_WAYLAND=1 is required\n"
                    "for HDR output without Gamescope.\n"
                    "Enable Gamescope or disable HDR to change this."
                )
            # Restore HDR checkbox — only if we previously disabled it
            if hasattr(self, "_hdr_cb") and hasattr(self, "_hdr_user_pref"):
                self._hdr_cb.setEnabled(True)
                self._hdr_cb.blockSignals(True)
                self._hdr_cb.setChecked(bool(self._hdr_user_pref))
                self._hdr_cb.blockSignals(False)
                self._hdr_cb.setToolTip(self._hdr_tooltip_base)
                del self._hdr_user_pref
            # Restore gamescope checkbox — but only re-enable it if gamescope is
            # actually installed. The init-time disable-when-missing logic would
            # otherwise be clobbered here every time the user toggles upscale off.
            if hasattr(self, "_gamescope_cb") and hasattr(self, "_gamescope_user_pref"):
                _gs_installed = bool(shutil.which("gamescope"))
                self._gamescope_cb.blockSignals(True)
                # Stashed pref can only be honoured if the binary is on PATH;
                # otherwise force off (matches the init-time disabled state).
                self._gamescope_cb.setChecked(bool(self._gamescope_user_pref) if _gs_installed else False)
                self._gamescope_cb.blockSignals(False)
                self._gamescope_cb.setEnabled(_gs_installed)
                if _gs_installed:
                    self._gamescope_cb.setToolTip(
                        "Wraps the launch command with gamescope.\n"
                        "Resolution is auto-detected from your primary screen.\n"
                        "When HDR is also on: adds --hdr-enabled and injects DXVK_HDR=1.\n"
                        "Requires gamescope to be installed (dnf install gamescope).\n"
                        "Not applied to Steam-type games."
                    )
                else:
                    self._gamescope_cb.setToolTip(
                        "Gamescope is not installed.\n"
                        "Install via:  dnf install gamescope\n"
                        "Then reopen this dialog."
                    )
                del self._gamescope_user_pref

    # ── Steam Launch Options generator ────────────────────────────────────
    # Three small methods, all inert with respect to launching: they read and
    # write widgets and one JSON column, and nothing else in NAGO consults
    # them. See the card's construction in _build() for the inclusion rule and
    # the list of variables deliberately left out.

    _STEAM_OPTS_COPY_TIP = "Copy the line to the clipboard"

    _STEAM_OPTS_DEFAULTS = {
        "no_esync": 0, "no_fsync": 0, "ntsync": "",
        "wow64": 0, "jp_locale": 0,
        "mangohud": 0, "fps_limit": 0,
        "gamescope": 0, "gs_w": "", "gs_h": "", "gs_r": "", "gs_probed": "",
        "hdr": 0,
        "fsr4_ver": "", "opti_dll": "",
        "env": "", "args": "",
    }

    def _load_steam_opts_state(self, raw: str):
        """Restore the generator's controls from the stored JSON blob.

        Tolerant by design: a missing, empty or corrupt value leaves the
        widgets at their constructed defaults rather than raising inside
        _build(). A half-restored generator is a cosmetic problem; an
        exception here would take the whole Edit dialog down."""
        try:
            data = json.loads(raw) if raw else {}
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
        # Distinguishes "never saved" from "saved, with these values" so the
        # lazy resolution prefill can leave a saved entry alone.
        self._st_opts_had_saved = bool(data)
        d = {**self._STEAM_OPTS_DEFAULTS, **data}

        # ntsync was briefly a "No NTsync" checkbox (06-09 07:40 - 18:15) and is
        # a dropdown again. Fold the checkbox state back onto the dropdown.
        if "ntsync" not in data and data.get("no_ntsync"):
            d["ntsync"] = "off"
        # wined3d was dropped from this card on 06-09: PROTON_USE_WINED3D is a
        # rare enough need that the Env field covers it. A blob still carrying
        # the key is simply ignored — the emitter no longer reads it.

        for _w, _k in ((self._st_no_esync, "no_esync"), (self._st_no_fsync, "no_fsync"),
                       (self._st_wow64, "wow64"), (self._st_legacy_dx, "legacy_dx"),
                       (self._st_jp_locale, "jp_locale"), (self._st_mangohud, "mangohud"),
                       (self._st_gamescope, "gamescope"), (self._st_hdr, "hdr")):
            _w.setChecked(bool(d.get(_k, 0)))

        # A version saved before the list was dropped (4.1.0, 4.0.2…) means
        # "on" — load it as Auto, or the switch would silently read Off.
        if d.get("fsr4_ver"):
            d["fsr4_ver"] = "1"
        for _c, _k in ((self._st_ntsync_combo, "ntsync"),
                       (self._st_fsr4_combo, "fsr4_ver"),
                       (self._st_opti_combo, "opti_dll")):
            for _i in range(_c.count()):
                if _c.itemData(_i) == d.get(_k):
                    _c.setCurrentIndex(_i)
                    break

        for _i in range(self._st_fps_combo.count()):
            if self._st_fps_combo.itemData(_i) == d.get("fps_limit"):
                self._st_fps_combo.setCurrentIndex(_i)
                break

        # Blank stored resolution means "never saved" — keep the detected
        # prefill the fields were constructed with rather than blanking them.
        for _e, _k in ((self._st_gs_w, "gs_w"), (self._st_gs_h, "gs_h"),
                       (self._st_gs_r, "gs_r")):
            _v = str(d.get(_k, "") or "").strip()
            if _v:
                _e.setText(_v)
        self._st_gs_probed = str(d.get("gs_probed", "") or "")
        self._st_env_input.setText(str(d.get("env", "") or ""))
        self._st_args_input.setText(str(d.get("args", "") or ""))

    def _prefill_steam_gs_res(self):
        """Fill or refresh the gamescope resolution fields from the display.

        Runs at most once per dialog, deferred until the cards are actually
        shown (the probe is a `kscreen-doctor -o` subprocess on the UI thread,
        and native/Proton entries never display these cards).

        Three cases:
          * no saved blob            -> probe and fill.
          * fields still hold exactly what the probe last wrote -> probe again
            and update. Without this, changing monitor or refresh rate leaves
            every saved Steam entry pinned to the old mode, silently, because
            a launch-options string is static text and cannot re-read anything
            at launch the way NAGO's own gamescope path does.
          * fields differ from that  -> hand-edited, or deliberately cleared so
            the emitter omits -W/-H/-r. Left alone permanently.

        The stored fingerprint is what makes the last two distinguishable. A
        blob written before the fingerprint existed has none, so it falls into
        the third case and is never touched — conservative, which is the right
        way round for a value the user may have chosen on purpose (capping
        gamescope below the panel's rate is a legitimate thing to want)."""
        if self._st_gs_prefilled:
            return
        self._st_gs_prefilled = True
        _cur = "{}x{}@{}".format(self._st_gs_w.text().strip(),
                                 self._st_gs_h.text().strip(),
                                 self._st_gs_r.text().strip())
        if self._st_opts_had_saved and _cur != (self._st_gs_probed or ""):
            return
        try:
            _w, _h, _r = _gamescope_resolution()
        except Exception:
            _w, _h, _r = (1920, 1080, 60)
        for _e, _v in ((self._st_gs_w, _w), (self._st_gs_h, _h), (self._st_gs_r, _r)):
            _e.setText(str(_v))
        self._st_gs_probed = f"{_w}x{_h}@{_r}"
        self._rebuild_steam_opts()

    def _steam_opts_state(self) -> dict:
        """Current control states, for serialisation into the steam_opts column."""
        return {
            "no_esync":  int(self._st_no_esync.isChecked()),
            "no_fsync":  int(self._st_no_fsync.isChecked()),
            "ntsync":    self._st_ntsync_combo.currentData() or "",
            "wow64":     int(self._st_wow64.isChecked()),
            "jp_locale": int(self._st_jp_locale.isChecked()),
            "legacy_dx": int(self._st_legacy_dx.isChecked()),
            "mangohud":  int(self._st_mangohud.isChecked()),
            "fps_limit": int(self._st_fps_combo.currentData() or 0),
            "gamescope": int(self._st_gamescope.isChecked()),
            "gs_w":      self._st_gs_w.text().strip(),
            "gs_h":      self._st_gs_h.text().strip(),
            "gs_r":      self._st_gs_r.text().strip(),
            "gs_probed": self._st_gs_probed,
            "hdr":       int(self._st_hdr.isChecked()),
            "fsr4_ver":  self._st_fsr4_combo.currentData() or "",
            "opti_dll":  self._st_opti_combo.currentData() or "",
            "env":       self._st_env_input.text().strip(),
            "args":      self._st_args_input.text().strip(),
        }

    def _st_split_pasted_line(self, src):
        """A launch line containing %command% in the Env or Game arguments
        field (pasted from a guide, or from Steam itself) is sorted into the
        fields where it belongs, and %command% is removed — NAGO places the
        one real %command% itself.

        Before %command%: env vars (and wrappers such as gamemoderun) → Env.
          Leading -/+ tokens there are game arguments typed in the wrong
          spot → Game arguments.
        After %command%: game arguments → Game arguments, ahead of what the
          field already held.
        Quoted values stay whole. Runs only when %command% is in the text, so
        ordinary typing is never touched."""
        text = src.text()
        if not re.search(r"(?i)%command%", text):
            return
        _tok = lambda t: re.findall(r"""(?:[^\s"']+|"[^"]*"|'[^']*')+""", t)
        before, _, after = re.split(r"(?i)(%command%)", text, maxsplit=1)
        after = re.sub(r"(?i)%command%", " ", after)
        env_part, arg_part = [], []
        _prefix = False
        for t in _tok(before):
            if not _prefix and t[:1] in "-+":
                arg_part.append(t)
                continue
            if not re.match(r"[A-Za-z_][A-Za-z0-9_]*=", t):
                _prefix = True
            env_part.append(t)
        arg_part += _tok(after)
        if src is self._st_env_input:
            new_env = " ".join(env_part)
            new_args = " ".join(arg_part + _tok(self._st_args_input.text()))
        else:
            new_env = " ".join(_tok(self._st_env_input.text()) + env_part)
            new_args = " ".join(arg_part)
        for w, v in ((self._st_env_input, new_env), (self._st_args_input, new_args)):
            if w.text() != v:
                w.blockSignals(True)
                w.setText(v)
                w.blockSignals(False)
        self._rebuild_steam_opts()

    def _rebuild_steam_opts(self, *_):
        """Compose the one-line launch-options string from the controls.

        Emission order is fixed so the string doesn't reshuffle between opens:
        generated vars (stable order) -> user's extra env -> wrapper ->
        %command% -> game args. Only ticked options emit; nothing writes an
        explicit "=0", because Steam's launch options start from a clean slate
        rather than overriding an inherited value, so a zero would be noise.

        MANGOHUD_CONFIG is the one exception to "user env is passed through
        verbatim". It is lifted out of the Env field and merged, because
        emitting it twice would let the user's copy win by rightmost-assignment
        and silently drop both the FPS cap and read_cfg — and a MANGOHUD_CONFIG
        without read_cfg first makes MangoHud discard the user's config file
        entirely and fall back to its compiled-in defaults."""
        env: "list[str]" = []

        # Lift MANGOHUD_CONFIG out of the free-text env field so it can be
        # merged below instead of duplicated. Everything else in that field is
        # left byte-for-byte alone. Plain whitespace split, not shlex: rejoining
        # a shlex-split string would have to re-quote, and quotes in Steam's
        # launch-options field are exactly what we avoid emitting elsewhere.
        _extra = self._st_env_input.text().strip()
        _user_mh_cfg = ""
        if _extra and "MANGOHUD_CONFIG=" in _extra.upper():
            _kept = []
            for _tok in _extra.split():
                if _tok.upper().startswith("MANGOHUD_CONFIG="):
                    _user_mh_cfg = _tok.split("=", 1)[1].strip("\"'")
                else:
                    _kept.append(_tok)
            _extra = " ".join(_kept)

        # Game arguments typed into the Env field (guides often give one line
        # like `VAR=1 -BattlEye -foo=bar %command%`) would land BEFORE
        # %command%, where the shell runs "-BattlEye" as the program and the
        # game never starts. Leading -/+ tokens move to after %command%, ahead
        # of the Game arguments field. Only while the field is still a list of
        # VAR=value pairs: from the first bare word on (gamemoderun, gamescope
        # -f --, …) it's a command prefix and stays exactly as typed. The split
        # keeps quoted values whole ("$HOME/…/Proton BattlEye Runtime/").
        _env_args = []
        if _extra:
            _kept = []
            _prefix = False
            for _tok in re.findall(r"""(?:[^\s"']+|"[^"]*"|'[^']*')+""", _extra):
                if not _prefix and _tok[:1] in "-+":
                    _env_args.append(_tok)
                    continue
                if not re.match(r"[A-Za-z_][A-Za-z0-9_]*=", _tok):
                    _prefix = True
                _kept.append(_tok)
            _extra = " ".join(_kept)

        def _mh_cfg(existing: str, fps: int) -> str:
            """MANGOHUD_CONFIG with read_cfg guaranteed first.

            merge_mangohud_fps_limit already front-loads read_cfg, but it
            returns `existing` untouched when fps is 0 — correct at the launch
            path, where a 0 means NAGO isn't touching MANGOHUD_CONFIG at all.
            Here NAGO is the one emitting the variable either way, so the
            guarantee has to hold with no FPS limit set too."""
            # Steam knows the game's exe, NAGO doesn't here — the global
            # MangoHud.conf is the file to take the cycle list from.
            _cyc = mangohud_fps_cycle()[0]
            if not fps:
                # "No FPS cap": start unlimited even if MangoHud.conf's list
                # starts at a cap (mangohud_uncapped_config).
                existing = mangohud_uncapped_config(existing or "", _cyc)
            merged = merge_mangohud_fps_limit(
                existing or "", fps, nago_fps_cycle(_cyc))
            terms = [t.strip() for t in merged.split(",") if t.strip()]
            terms = [t for t in terms if t.lower() != "read_cfg"]
            return ",".join(["read_cfg"] + terms) if terms or existing else ""

        if self._st_no_esync.isChecked():
            env.append("PROTON_NO_ESYNC=1")
        if self._st_no_fsync.isChecked():
            env.append("PROTON_NO_FSYNC=1")
        _nt = self._st_ntsync_combo.currentData() or ""
        if _nt == "on":
            env.append("PROTON_USE_NTSYNC=1")
        elif _nt == "off":
            env.append("PROTON_NO_NTSYNC=1")
            env.append("PROTON_USE_NTSYNC=0")
        if self._st_wow64.isChecked():
            env.append("PROTON_USE_WOW64=1")
        if self._st_legacy_dx.isChecked():
            env.extend(f"{k}={v}" for k, v in _LEGACY_DX_ENV.items())
        if self._st_jp_locale.isChecked():
            # HOST_LC_ALL first: current Proton starts Wine with LC_ALL=C and
            # ignores a bare LANG from launch options, so LANG alone is a
            # no-op. LANG rides along for the non-Wine side of the container.
            env.append("HOST_LC_ALL=ja_JP.UTF-8")
            env.append("LANG=ja_JP.UTF-8")
        _gs_on = self._st_gamescope.isChecked()
        _mh_wrap = False
        _fps = int(self._st_fps_combo.currentData() or 0)
        # Switch off with a cap: MangoHud hidden, for the cap only (same as
        # NAGO's own launches) — not if the Env box says MANGOHUD=0.
        _mh_hidden = (not self._st_mangohud.isChecked() and _fps > 0
                      and not re.search(r"(?:^|\s)MANGOHUD=0(?:\s|$)", _extra))
        if self._st_mangohud.isChecked() or _mh_hidden:
            # With Gamescope: `gamescope … -- mangohud %command%`, the same
            # order NAGO's own launches use. MANGOHUD=1 in front of gamescope
            # would put the HUD on gamescope's own surface instead.
            if _gs_on:
                _mh_wrap = True
            else:
                env.append("MANGOHUD=1")
            _cfg = _mh_cfg(_user_mh_cfg, _fps)
            if _mh_hidden:
                _cfg = mangohud_add_no_display(_cfg)
            if _cfg:
                env.append("MANGOHUD_CONFIG=" + _cfg)
                _user_mh_cfg = ""
        _gs_on = self._st_gamescope.isChecked()
        if self._st_hdr.isChecked():
            # Mirrors build_umu_env's own HDR branch exactly (see the block
            # around "Gamescope owns the HDR pipeline"), so a Steam entry and a
            # Proton entry end up asking for HDR the same way.
            if _gs_on:
                # Gamescope owns the pipeline. DXVK_HDR only — PROTON_ENABLE_HDR
                # implies the wine-wayland driver, which conflicts with running
                # under gamescope.
                env.append("DXVK_HDR=1")
            else:
                # Wayland route. PROTON_ENABLE_HDR does NOT bring the Wayland
                # driver up on its own despite GE's docs saying it should, so
                # PROTON_ENABLE_WAYLAND has to be set explicitly alongside it.
                # *_USE_* are second accepted spellings of the same two compat
                # flags, inert on builds that don't parse them.
                env.append("PROTON_ENABLE_WAYLAND=1")
                env.append("PROTON_USE_WAYLAND=1")
                env.append("PROTON_ENABLE_HDR=1")
                env.append("PROTON_USE_HDR=1")
        if _gs_on and not re.search(r"(?:^|\s)PROTON_(?:ENABLE|USE)_WAYLAND=", _extra):
            # Wine's Wayland driver off under gamescope — see the launch path
            # (Proton Wineland enables it by default). Skipped when the Env
            # box sets either spelling: the user's value wins (Rule 12).
            env.append("PROTON_ENABLE_WAYLAND=0")
            env.append("PROTON_USE_WAYLAND=0")

        _ver = self._st_fsr4_combo.currentData() or ""
        # A version pinned in the Env box replaces the switch's =1 instead of
        # sitting beside it (it would win anyway, being rightmost — Rule 12 —
        # but the line read as two contradictory settings).
        if _ver and not re.search(r"(?:^|\s)PROTON_FSR4_UPGRADE=", _extra):
            env.append(f"PROTON_FSR4_UPGRADE={_ver}")
        # Wineland's name for the same request (see the launch path).
        if _ver and not re.search(r"(?:^|\s)PROTON_UPSCALER_UPGRADE=", _extra):
            env.append("PROTON_UPSCALER_UPGRADE=1")
        _dll = self._st_opti_combo.currentData() or ""
        if _dll:
            env.append("PROTON_USE_OPTISCALER=1")
            # "auto" is a UI sentinel, never a value: omitting the name is the
            # point, so protonfixes falls back to its own dxgi.dll default.
            if _dll != "auto":
                env.append(f"PROTON_OPTISCALER_NAME={_dll}")

        # Typed MANGOHUD_CONFIG with the MangoHud box unticked: still emitted
        # through _mh_cfg, so read_cfg is present and the user's config file
        # survives. Cleared above when the MangoHud block already consumed it.
        if _user_mh_cfg:
            _cfg = _mh_cfg(_user_mh_cfg, 0)
            if _cfg:
                env.append("MANGOHUD_CONFIG=" + _cfg)

        # User's remaining pairs last so a duplicate of a generated var wins —
        # the shell applies the rightmost assignment.
        # %command% typed or pasted into the Env field (e.g. a whole launch
        # line pasted there) would put it in the output twice — NAGO adds the
        # one real %command% below. Case-insensitive: a pasted %COMMAND% is
        # the same slip.
        if _extra:
            _extra = re.sub(r"(?i)\s*%command%\s*", " ", _extra).strip()
        if _extra:
            env.append(_extra)

        parts = list(env)

        if _gs_on:
            _gs = ["gamescope"]
            for _flag, _widget in (("-W", self._st_gs_w), ("-H", self._st_gs_h),
                                   ("-r", self._st_gs_r)):
                _v = _widget.text().strip()
                if _v.isdigit() and int(_v) > 0:
                    _gs += [_flag, _v]
            _gs.append("-f")
            if self._st_hdr.isChecked():
                _gs.append("--hdr-enabled")
            _gs.append("--")
            parts += _gs

        if _mh_wrap:
            parts.append("mangohud")
        parts.append("%command%")

        _args = " ".join(_env_args + [self._st_args_input.text().strip()]).strip()
        if _args:
            # %command% must appear exactly once — Steam's substitution is
            # undefined with two, and a user pasting an existing launch-options
            # string into Args is the obvious way to end up with a second one.
            _args = re.sub(r"(?i)\s*%command%\s*", " ", _args).strip()
            if _args:
                parts.append(_args)

        self._st_output.setPlainText(" ".join(p for p in parts if p))

    def _on_steam_opts_copy(self):
        """Copy the generated line and confirm it visibly.

        A :pressed rule is not enough on its own here. Press feedback lasts
        exactly as long as the mouse button is held — a few tens of ms — and it
        says "you clicked", not "the clipboard now holds this". For an action
        whose entire result is invisible, the confirmation has to outlive the
        click, so the label reads "Copied" for 1.5s."""
        try:
            _cb = QApplication.clipboard()
            if _cb is None:
                return
            _cb.setText(self._st_output.toPlainText())
        except Exception as e:
            _NAGOLog.session(f"[warn] steam launch-options copy: {e}")
            return
        self._st_copy_btn.setText("Copied")
        self._st_copy_btn.setToolTip("Copied")

        def _restore():
            # The dialog can be closed inside this 1.5s window. Touching a
            # deleted C++ wrapper raises RuntimeError, which is the check to
            # make here — `sip` is NOT a module-level import in this file (it
            # is pulled in locally at each of the three call sites that need
            # it), so reaching for sip.isdeleted() from a deferred lambda
            # raises NameError instead of guarding anything.
            try:
                self._st_copy_btn.setText("Copy")
                self._st_copy_btn.setToolTip(self._STEAM_OPTS_COPY_TIP)
            except RuntimeError:
                pass

        QTimer.singleShot(1500, _restore)

    _MH_DESC_ON = "Performance overlay"
    _MH_DESC_HIDDEN = "Hidden · FPS capped"

    def _sync_mh_desc(self):
        """MangoHud switch subtitle: says when MangoHud will run hidden (switch
        off, an FPS cap set) so the cap working with the switch off isn't a
        mystery."""
        for cb, combo in ((getattr(self, "_mangohud_cb", None), getattr(self, "_fps_limit_combo", None)),
                          (getattr(self, "_st_mangohud", None), getattr(self, "_st_fps_combo", None))):
            if cb is None or combo is None or not getattr(cb, "_switch", False):
                continue
            hidden = (not cb.isChecked() and bool(combo.currentData() or 0)
                      and combo.isEnabled())
            want = self._MH_DESC_HIDDEN if hidden else self._MH_DESC_ON
            if getattr(cb, "_desc", "") != want:
                cb.setDescription(want)

    def _sync_mangohud_state(self, kind: str | None = None):
        """MangoHud + FPS dropdown: hidden for Steam, disabled for NW.js.

        Steam hides them (see _on_type_change): Steam users get MangoHud from
        the Launch Options generator, so a greyed box would point nowhere.

        NW.js greys them out instead, keeping the tick visible so the stored
        choice stays legible, with the reason in the tooltip (Qt still shows
        tooltips on disabled widgets). NW.js is Chromium: measured on
        hardware (id 227, NW.js 0.116.0), `mangohud nw …` hangs before NW.js
        prints a single line — with dlsym hooking off, and with
        --in-process-gpu, alike — so the LD_PRELOAD itself is the problem.
        MANGOHUD=1 alone (Vulkan layer) starts the game but draws no HUD,
        even with --use-angle=vulkan. MangoHud's own blacklist already
        excludes Chromium/CEF front-ends (steamwebhelper, EpicWebHelper,
        UplayWebCore…); `nw` just isn't on it.

        Keyed on the checkbox, not on a usable runtime — same rule as the
        Proton page. The stored mangohud_enabled is deliberately NOT
        zeroed at save (unlike Steam): a disabled QCheckBox keeps its checked
        state, the save path reads it as usual, and if the runtime is
        unusable the launch falls back to Proton, where MangoHud works. The
        launch path gates on _nwjs_active, which is what protects the process.

        A missing mangohud binary wins over NW.js: the build-time stash
        (_mh_missing_pref) keeps the box disabled with its install hint."""
        if kind is None:
            kind = self.type_combo.currentData()
        cb    = getattr(self, "_mangohud_cb", None)
        combo = getattr(self, "_fps_limit_combo", None)
        if cb is None or combo is None:
            return
        _nwjs = (hasattr(self, "_use_nwjs_cb")
                 and self._use_nwjs_cb.isChecked())
        _installed = not hasattr(self, "_mh_missing_pref")
        _steam = (kind == "steam")
        cb.setVisible(not _steam)
        combo.setVisible(not _steam)
        cb.setEnabled(_installed and not _nwjs)
        combo.setEnabled(_installed and not _nwjs)
        if _installed:
            _why = ("Not available through the NW.js runtime \u2014 MangoHud hangs\n"
                    "NW.js on launch. Untick \u201cRun through the NW.js runtime\u201d\n"
                    "to use it; your setting here is kept.")
            cb.setToolTip(_why if _nwjs else getattr(self, "_mh_tooltip", ""))
            combo.setToolTip(_why if _nwjs else getattr(self, "_fps_tooltip", ""))
        self._sync_mh_desc()

    def _on_type_change(self, idx):
        kind = self.type_combo.itemData(idx)
        is_proton = (kind == "proton")
        is_steam  = (kind == "steam")
        is_gog    = (kind == "gog")
        is_manual = kind in ("native", "proton")  # types with a manual exe path

        getattr(self, "_sync_wine_toggle_state", lambda: None)()
        # Clear any stale store hint from a previous browse — switching runner
        # means whatever was detected is no longer relevant.
        self._set_store_hint("")

        # Switch to the page for this runner type.
        # Add flow runner page: 0=Native  1=Proton  2=Import(Steam/GOG)
        # Edit flow _src_stack: 0=Native/Proton exe  1=Steam  2=GOG
        if not self.game:
            # In Add flow, kind can be "native", "proton", "steam", or "gog".
            # "steam" and "gog" are sub-states of the Import runner — the
            # runner page stays on Import. Only switch it for genuine runner
            # changes (native/proton).
            _r1 = {"native": 0, "proton": 1}
            if kind in _r1:
                self._add_runner_page = _r1[kind]
                if hasattr(self, "_row2_stack"):
                    self._row2_stack.setCurrentIndex(0)
            # "steam"/"gog" from Import sub-picker: row2/_hint already
            # switched by _on_import_source_picked.
            self._sync_exe_browse_btn_state()
        else:
            _page = {"steam": 1, "gog": 2}.get(kind, 0)
            self._src_stack.setCurrentIndex(_page)

        # Mirror selected game title into the name field; respect current GOG mode.
        # In the add flow, clear a stale auto-populated name when switching to a
        # manual type so the field doesn't mislead before the user browses.
        _is_new = not (self.game and self.game.get("id"))
        if is_steam:
            self._on_steam_game_picked(self.steam_combo.currentIndex())
        elif is_gog:
            if getattr(self, "_gog_mode", "import") != "browse":
                self._on_gog_game_picked(self.gog_combo.currentIndex())
        elif is_manual and _is_new:
            # Switching to Proton/Native in add flow — clear auto-populated name
            # only if the exe field is also empty (nothing browsed yet)
            if not self._active_exe_input().text().strip():
                self.name_input.setPlainText("")

        # The Steam generator's resolution fields prefill lazily, and only for
        # a Steam entry (see _st_num in _build).
        if is_steam and hasattr(self, "_st_output"):
            self._prefill_steam_gs_res()
        self._vn_jp_locale_cb.setEnabled(is_proton or is_gog)
        self._use_wined3d_cb.setEnabled(is_proton or is_gog)
        self._use_wow64_cb.setEnabled(is_proton or is_gog)
        if hasattr(self, "_legacy_dx_cb"):
            self._legacy_dx_cb.setEnabled(is_proton or is_gog)
        self._sync_upscale_conflicts()
        self._use_gstreamer_cb.setEnabled(is_proton or is_gog)
        self._no_esync_cb.setEnabled(is_proton or is_gog)
        self._no_fsync_cb.setEnabled(is_proton or is_gog)
        self._no_ntsync_cb.setEnabled(is_proton or is_gog)
        for w in (self.launch_args_input, self.env_vars_input,
                  self.pre_launch_input, self.post_exit_input):
            w.setEnabled(not is_steam)
        if hasattr(self, "_hdr_cb"):
            # Shown for Steam too: NAGO flips the display into HDR via
            # kscreen-doctor regardless of who owns the process.
            self._hdr_cb.setVisible(True)
        if hasattr(self, "_gamescope_cb"):
            # Gamescope wraps the command, which NAGO never gets to do for a
            # steam:// handoff.
            self._gamescope_cb.setVisible(not is_steam)
        # MangoHud + its FPS dropdown are hidden for Steam for the same
        # reason; Steam users get MangoHud from the Launch Options generator.
        # NW.js disables the same pair instead — see _sync_mangohud_state.
        self._sync_mangohud_state(kind)
        # Resize dialog to fit the new layout, then re-center if needed
        self._lock_height()
        QTimer.singleShot(0, self._snap_inside_screen)

    def _snap_inside_screen(self):
        """Nudge the dialog back inside the screen if any edge spilled over."""
        screen = self._target_screen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        geo = self.frameGeometry()
        x, y = geo.left(), geo.top()
        # Bottom edge first, then right
        if geo.bottom() > avail.bottom():
            y = max(avail.top(), avail.bottom() - geo.height())
        if geo.right() > avail.right():
            x = max(avail.left(), avail.right() - geo.width())
        if geo.top() < avail.top():
            y = avail.top()
        if geo.left() < avail.left():
            x = avail.left()
        if (x, y) != (geo.left(), geo.top()):
            self.move(x, y)

    def _populate_steam_games(self):
        self._steam_populated = True
        games = find_steam_games()
        self.steam_combo.blockSignals(True)
        self.steam_combo.clear()
        if not games:
            self.steam_combo.addItem("No Steam games detected", userData="")
            self.steam_hint.setText("No Steam games found.")
        else:
            for g in games:
                label = f"{g['name']}  —  appid {g['appid']}"
                self.steam_combo.addItem(label, userData=g["appid"])
            self.steam_hint.setText(f"Found {len(games)} Steam game{'s' if len(games) != 1 else ''}.")
        self.steam_combo.blockSignals(False)

    def _rescan_steam(self):
        current = self.steam_combo.currentData()
        self._populate_steam_games()
        if current:
            for i in range(self.steam_combo.count()):
                if self.steam_combo.itemData(i) == current:
                    self.steam_combo.setCurrentIndex(i)
                    break

    def _on_steam_game_picked(self, idx: int):
        """When a Steam game is selected, the Game Name field always reflects its title."""
        if idx < 0:
            return
        appid = self.steam_combo.itemData(idx)
        if not appid:
            return
        if appid == getattr(self, "_steam_synthetic_appid", None):
            return  # placeholder for an uninstalled game — never a "pick"
        label = self.steam_combo.itemText(idx)
        # Strip the "  —  appid 12345" suffix to get just the title
        title = label.rsplit("  —  appid", 1)[0].strip()
        if title:
            self._autofill_name(title, force=True)

    def _populate_gog_games(self, source: "str | None" = None):
        # Default (no source): today's merged, deduplicated Heroic+Lutris list —
        # used by the unconditional build-time call and by Edit's match lookup,
        # both of which must keep seeing every detected install regardless of
        # origin. source="lutris"/"heroic" is only passed by the Add flow's
        # Import sub-picker, which is filtering to one source on purpose.
        if source == "heroic":
            games = find_gog_games_heroic()
            _src_label = "Heroic"
        elif source == "lutris":
            games = find_gog_games_lutris()
            _src_label = "Lutris"
        elif source == "minigalaxy":
            games = find_gog_games_minigalaxy()
            _src_label = "Minigalaxy"
        else:
            games = find_all_gog_games()
            _src_label = ""
        self.gog_combo.blockSignals(True)
        self.gog_combo.clear()
        if not games:
            self.gog_combo.addItem(
                f"No {_src_label} games detected" if _src_label else "No games detected",
                userData={}
            )
            self.gog_hint.setText(
                f"No {_src_label} games found." if _src_label
                else "No games found. Install via Heroic or Lutris first."
            )
        else:
            for g in games:
                # Not "GOG" — Heroic/Lutris may surface other stores later
                # (Amazon, Epic, etc.), so this stays generic on purpose.
                item_source = g.get("source", "")
                label = f"{g['name']}  —  {item_source}"
                self.gog_combo.addItem(label, userData=g)
            self.gog_hint.setText(
                f"Found {len(games)} {_src_label} game{'s' if len(games) != 1 else ''}."
                if _src_label else
                f"Found {len(games)} game{'s' if len(games) != 1 else ''}."
            )
        self.gog_combo.blockSignals(False)

    def _rescan_gog(self):
        """GOG Rescan button: repopulate list, restore selection.
        _on_gog_game_picked fires via currentIndexChanged when selection is restored,
        handling the umu search — no need to call it explicitly here."""
        current_exe = (self.gog_combo.currentData() or {}).get("exe_path", "")
        self._populate_gog_games(source=getattr(self, "_gog_import_source", None))
        if current_exe:
            for i in range(self.gog_combo.count()):
                d = self.gog_combo.itemData(i) or {}
                if d.get("exe_path") == current_exe:
                    self.gog_combo.setCurrentIndex(i)
                    break
        else:
            # No previous selection — fire search for whatever landed as current
            self._on_gog_game_picked(self.gog_combo.currentIndex())

    def _on_gog_game_picked(self, idx: int):
        """GOG Import: combo item selected → update the name."""
        if idx < 0:
            return
        data = self.gog_combo.itemData(idx)
        if not data or not isinstance(data, dict):
            return
        title = data.get("name", "")
        if title:
            self._autofill_name(title, force=True)

    def _autofill_name(self, text: str, force: bool = False) -> None:
        """Fill the name field with a detected name.

        Add: replaces the field only while it's empty or still holds the last
        name NAGO filled in — a name you typed survives a re-Browse. Edit:
        only an empty field is filled. force=True is for explicit picks (a
        game chosen in the Steam/GOG import list), which always set it."""
        text = clean_game_name(text)
        if not text:
            return
        cur = clean_game_name(self.name_input.toPlainText())
        if not force:
            if self.game and self.game.get("id"):
                if cur:
                    return
            elif cur and cur != self._name_auto:
                return
        if cur != text:
            self.name_input.setPlainText(text)
        self._name_auto = text

    def _active_exe_input(self):
        """Return the shared exe QLineEdit. Kept as a method so all call
        sites are unchanged — exe_input is now a single shared widget in
        both Add and Edit flows (no per-page duplication needed)."""
        return self.exe_input

    def _active_exe_hint(self):
        """Return the shared exe hint QLabel."""
        return self.exe_hint

    def _on_proton_mode_picked(self, mode: str):
        """Browse/Install mode toggle — lives on the exe path card (Add flow,
        Proton runner only). Browse is the existing default (today's
        exe_input flow, untouched); Install repurposes the exe row's Browse
        button to run a Windows installer into this game's prefix instead of
        opening the file picker (see _on_exe_browse_btn_clicked).

        Switching to Install: stashes any existing exe path and clears the
        field — the field is irrelevant while in Install mode and a stale
        path would be confusing.
        Switching to Browse: restores the stashed path so the user doesn't
        lose a path they already picked."""
        _exe = self._active_exe_input()
        if mode == "install":
            # Stash current path and clear the field
            self._browse_exe_stash = _exe.text()
            _exe.setText("")
            _h = self._active_exe_hint()
            _h.setText("")
            _h.setVisible(False)
            self._set_store_hint("")
        elif mode == "browse":
            # Restore stashed path if we have one
            if self._browse_exe_stash:
                _exe.setText(self._browse_exe_stash)
                self._scan_exe_for_store(self._browse_exe_stash)
        self._proton_install_mode = mode
        self._sync_exe_browse_btn_state()

    def _exe_browse_is_install_mode(self) -> bool:
        """True when the exe Browse button is in Install mode — Proton, Add flow only."""
        return bool(
            not self.game
            and getattr(self, "_add_runner_page", 0) == 1   # Proton
            and getattr(self, "_proton_install_mode", "browse") == "install"
        )

    def _resolve_installed_exe(self, pfx, pre_set, pre_uninstall=None, result=None):
        """After an install completes, fill the exe / install folder / name.

        The detection itself is compute_install_result — normally already run
        on the Run-in-Prefix worker thread and passed in as `result`, so the
        folder walks never block the dialog. Without a result it is computed
        here (same answer, just on this thread). Never raises."""
        try:
            if result is None:
                result = compute_install_result(pfx, pre_set, pre_uninstall or set())
            self._apply_install_result(result, pfx)
        except Exception as e:
            _NAGOLog.session(f"[warn] install exe detection failed: {e}")

    def _apply_install_result(self, result: dict, pfx) -> None:
        """UI half of the post-install detection: adopt the exe, or ask."""
        kind = (result or {}).get("kind")
        if kind == "adopt":
            self._adopt_resolved_exe(result["exe"], install_dir=result.get("install_dir", ""),
                                     name=result.get("name", ""))
        elif kind == "pick":
            dlg = _InstalledExePicker(result["cands"], result["all"],
                                      result.get("root") or str(pfx), self,
                                      **({"folder_mode": True} if result.get("folder_mode") else {}))
            if dlg.exec() and dlg.selected:
                self._adopt_resolved_exe(dlg.selected,
                                         install_dir=result.get("install_dir", ""),
                                         name=result.get("name", ""))

    def _adopt_resolved_exe(self, exe: str, install_dir: str = "", name: str = ""):
        """Promote a detected exe to a first-class Browse selection. Writing it
        into exe_input alone is not enough, and worse, gets destroyed:
        - install_dir / store hint only populate on Browse-confirm or
          editingFinished — a programmatic setText fires neither, so Save
          would go out missing the root path;
        - switching to Browse restores _browse_exe_stash, which still holds
          the PRE-install field content — overwriting the resolved exe.
        So: update the stash first, switch modes through the real handler
        (button states, hint visibility, one code path), then run the same
        post-pick plumbing a hand-browsed exe gets.

        install_dir/name (Stage 3b): when the registry gave the folder and/or a
        clean title, pass them so the root field uses the installer's own
        InstallLocation (not the _find_install_dir heuristic) and the name
        fills from the manifest — both only when not already set by the user."""
        # Capture the user's typed name BEFORE the plumbing runs.
        # _scan_exe_for_store overwrites new-game names with an exe-stem
        # fallback ("zero.exe" → "Zero"); we can't stop it, so we record the
        # original here and reinstate the right value in _finalize_resolved_name.
        _prev_name = self.name_input.toPlainText().strip()
        self._browse_exe_stash = exe
        self._on_proton_mode_picked("browse")
        self._active_exe_input().setText(exe)
        if install_dir and Path(install_dir).is_dir():
            self._auto_populate_install_dir(exe, override_dir=install_dir)
        else:
            self._auto_populate_install_dir(exe)
        self._scan_exe_for_store(exe)
        self._finalize_resolved_name(_prev_name, name)

    def _finalize_resolved_name(self, prev_name: str, detected: str) -> None:
        """Settle the name field after the exe-set plumbing ran. Priority:
        a name the user typed themselves wins (reinstated if the plumbing's
        exe-stem fallback overwrote it); otherwise the manifest/registry title
        (richer than the exe stem); otherwise leave the fallback in place. Add
        flow only — install mode requires no saved game."""
        prev_name = clean_game_name(prev_name)
        detected = clean_game_name(detected)
        try:
            if prev_name and prev_name != self._name_auto:
                # Typed by you — reinstate it if anything replaced it.
                if clean_game_name(self.name_input.toPlainText()) != prev_name:
                    self.name_input.setPlainText(prev_name)
            elif detected:
                self._autofill_name(detected)
        except Exception:
            pass

    @staticmethod
    def _install_exe_rank(path: str):
        """See the module-level _install_exe_rank."""
        return _install_exe_rank(path)

    def _sync_exe_browse_btn_state(self):
        """Single source of truth for the doubled exe Browse/Install button's
        visual state (text/icon/tooltip) — Proton-only, Add flow. Called from
        both the toggle handler and _on_type_change instead of duplicating
        this logic at each call site, the same lesson learned from the
        tooltip-duplication bug fixed earlier this session."""
        if not hasattr(self, "_exe_browse_btn"):
            return
        _is_install = self._exe_browse_is_install_mode()
        if _is_install:
            self._set_prefix_run_button_state(self._exe_browse_btn, running=False)
        else:
            self._exe_browse_btn.setIcon(QIcon())
            self._exe_browse_btn.setText("Browse…")
            self._exe_browse_btn.setToolTip("")
        _h = self._active_exe_hint()
        _h.setText("")
        _h.setVisible(False)
        if hasattr(self, "_inst_options_row"):
            self._inst_options_row.setVisible(_is_install)
        if hasattr(self, "_install_dir_widget"):
            self._install_dir_widget.setVisible(not _is_install and self._entity != "tool")
        if getattr(self, "_prefix_dropdown_widget", None) is not None:
            self._prefix_dropdown_widget.setVisible(self._entity == "tool")
        if _is_install:
            self._exe_browse_btn.setToolTip(
                f"Runs a Windows installer (.exe/.msi) inside this {self._noun}'s prefix.\n"
                "Set the game executable via Browse afterward."
            )

    def _on_exe_browse_btn_clicked(self):
        """Browse button doubles as the Install trigger when the Browse/
        Install toggle is set to Install — same physical button, different
        action depending on mode. Browse mode (default, and the only
        behavior outside Proton): pick an already-installed exe via the
        existing _browse_exe. Install mode: run a Windows installer into
        this game's prefix via the existing _run_exe_in_prefix engine — same
        button doubles as Stop while a run is in progress (handled inside
        that method; the toggle itself locks for the duration, see
        _set_prefix_run_button_state)."""
        if self._exe_browse_is_install_mode():
            self._run_exe_in_prefix(button=self._exe_browse_btn)
        else:
            self._browse_exe()

    def _on_import_source_picked(self, val: str):
        """Import sub-picker (Steam/Lutris/Heroic) — Add flow only."""
        for b in self._import_src_btns:
            b.setChecked(b.text().strip().lower() == val)
        if hasattr(self, "_row2_stack"):
            self._row2_stack.setCurrentIndex(1 if val == "steam" else 2)
        if val == "steam":
            self._gog_import_source = None
            # Lazy: the Steam list is first read here (see _build). Kept on
            # later picks so switching sources doesn't lose the selection.
            if not getattr(self, "_steam_populated", False):
                self.steam_combo.blockSignals(True)
                self._populate_steam_games()
                self.steam_combo.blockSignals(False)
            self.type_combo.setCurrentIndex(3)
            # If already on Steam (type_combo stays at 3), force name refresh.
            if self.type_combo.currentIndex() == 3:
                self._on_steam_game_picked(self.steam_combo.currentIndex())
        else:
            self._gog_import_source = val
            # Populate BEFORE setting type_combo so the combo has games when
            # _on_type_change fires _on_gog_game_picked.
            self._populate_gog_games(source=val)
            self.type_combo.setCurrentIndex(2)
            # If type_combo was already on index 2 (switching Heroic↔Lutris),
            # setCurrentIndex is a no-op and _on_type_change never fires —
            # force name population from whatever landed at index 0.
            if self.type_combo.currentIndex() == 2:
                self._on_gog_game_picked(self.gog_combo.currentIndex())

    def _set_gog_mode(self, mode: str):
        """Switch GOG card between Import (Heroic/Lutris) and Browse (manual path) modes."""
        self._gog_mode = mode
        is_import = mode == "import"
        if self._gog_stack is not None:
            self._gog_stack.setCurrentIndex(0 if is_import else 1)
        if is_import:
            # The detected-store hint only means something mid-Browse — it
            # used to disappear for free when its old home (_gog_browse_hint)
            # was on a stack page that just became hidden. Now that it lives
            # in the always-visible card header, it needs clearing explicitly.
            self._set_store_hint("")

        # Swap signals — only the active page is wired.
        # connect()/disconnect() are gated on self._gog_picked_connected because
        # PyQt6 silently allows duplicate connects (no TypeError), which would make
        # _on_gog_game_picked fire more than once per selection.
        # gog_exe_input.editingFinished is intentionally NOT connected — detection
        # runs on Browse button click only, never on focus-loss from manual typing.
        if is_import:
            try:
                self.gog_exe_input.editingFinished.disconnect(self._on_gog_browse_editingfinished)
            except (TypeError, RuntimeError, AttributeError):
                pass
            if not self._gog_picked_connected:
                self.gog_combo.currentIndexChanged.connect(self._on_gog_game_picked)
                self._gog_picked_connected = True
        else:
            if self._gog_picked_connected:
                try:
                    self.gog_combo.currentIndexChanged.disconnect(self._on_gog_game_picked)
                except (TypeError, RuntimeError):
                    pass
                self._gog_picked_connected = False

        # The DLL hint follows whichever field now holds the exe.
        if getattr(self, "_gog_dll_rescan", None) is not None:
            self._gog_dll_rescan()

        # Fill the name for the now-active mode.
        if is_import:
            idx = self.gog_combo.currentIndex()
            data = self.gog_combo.itemData(idx) if idx >= 0 else None
            self._autofill_name(data.get("name", "") if isinstance(data, dict) else "",
                                force=True)
        else:
            self._autofill_name(getattr(self, "_gog_browse_name", ""))

    def _auto_populate_install_dir(self, exe_path: str, override_dir: str = "") -> None:
        """Auto-populate the install_dir field after an exe is set.
        Uses _find_install_dir (GOG/Epic breadcrumb walk, falls back to
        exe.parent).  Called on Browse confirm and editingFinished.
        Silently skips if the exe doesn't exist or no field is present
        (Edit Game Steam, GOG import).
        Add and Edit both use the shared _install_dir_input for every kind.

        override_dir (Stage 3b): a registry InstallLocation the installer
        recorded itself — ground truth, used verbatim instead of the heuristic
        walk when it's a real directory."""
        if not exe_path or not Path(exe_path).is_file():
            return
        if override_dir and Path(override_dir).is_dir():
            detected = str(override_dir)
        else:
            detected = _find_install_dir(exe_path)
        inp = getattr(self, "_install_dir_input", None)
        if inp is not None:
            inp.setText(detected)

    def _active_install_dir_input(self):
        """The install-folder input — the shared _install_dir_input in both
        Add and Edit for every runner kind."""
        return getattr(self, "_install_dir_input", None)

    def _browse_install_dir(self) -> None:
        """Folder picker for the install_dir field (both Native/Proton and
        GOG browse).  Uses QFileDialog.getExistingDirectory.
        Add Game always uses _install_dir_input; Edit Game picks by kind."""
        inp = getattr(self, "_install_dir_input", None)
        if inp is None:
            return
        # Start where the field points; a dead/empty field falls back to the
        # exe's directory (per request), then last_browse_dir.
        start = inp.text().strip()
        if not (start and Path(start).is_dir()):
            _exe = ""
            try:
                _exe = self._active_exe_input().text().strip()
            except Exception:
                pass
            if _exe and Path(_exe).is_file():
                start = str(Path(_exe).parent)
            else:
                start = self.config.get("last_browse_dir", str(Path.home()))
        folder = QFileDialog.getExistingDirectory(self, "Select Install Folder", start)
        if folder:
            inp.setText(folder)

    # ── Wine Prefix dropdown (Add/Edit Tool) ────────────────────────────────
    # Replaces the install-folder field for tools — a tool has no meaningful
    # "install folder" of its own (nothing reads it; see the Edit-flow's
    # existing hidden-but-round-tripped install_dir field). Lets a tool use
    # its own fresh prefix (default) or share an existing Game's, Tool's, or
    # Steam prefix. Sentinels: "__new__" (default), "__browse__" (opens a
    # folder picker), or a resolved absolute prefix path for an existing row.
    def _build_prefix_dropdown_widget(self) -> QWidget:
        wrap = QWidget()
        v = QVBoxLayout(wrap)
        v.setContentsMargins(0, 6, 0, 0)
        v.setSpacing(4)
        # NAGOComboBox: NAGO's established styled combo (custom chevron/divider
        # paint + its own floating popup) — a drop-in QComboBox replacement, so
        # every call below (addItem/insertSeparator/currentData/etc.) is
        # unchanged. Its popup renders separators itself via
        # AccessibleDescriptionRole, so ComboSeparatorDelegate — a plain-
        # QComboBox item delegate — would never even be consulted here.
        self._prefix_combo = NAGOComboBox()
        self._prefix_combo_prev_index = 0
        self._populate_prefix_combo()
        self._prefix_combo.currentIndexChanged.connect(self._on_prefix_combo_changed)
        v.addWidget(self._prefix_combo)
        self._prefix_dropdown_widget = wrap
        self._update_prefix_hint()
        return wrap

    def _populate_prefix_combo(self):
        """Fill the dropdown: New Prefix and Browse for Prefix (the two actions)
        at the top, then NAGO Prefixes (games), Tool Prefixes, Steam Prefixes —
        separators between groups, alphabetical within each. Any browsed/custom
        path lands at the very bottom under its own separator. Pre-selects the
        row's current prefix_path if editing an existing tool that references
        one."""
        combo = self._prefix_combo
        combo.blockSignals(True)
        combo.clear()
        self._prefix_has_custom = False  # no custom (browsed) item added yet
        # Editing an entry that already has its own prefix: say so. "New
        # Prefix" there read as if saving would create another one. Same
        # "__new__" data, so saving behaves exactly as before.
        _own = False
        _g = self.game or {}
        if _g.get("id"):
            _po = _g.get("prefix_owned")
            _own = True if _po is None else bool(int(_po or 0))
        self._prefix_first_is_own = _own
        if _own:
            try:
                _own_name = resolve_prefix(_g, persist=False).name
            except Exception:
                _own_name = ""
            combo.addItem(f"Own Prefix{_COMBO_SEP}{_own_name}" if _own_name else "Own Prefix",
                          userData="__new__")
            if _own_name:
                combo.setItemData(0, _own_name, _COMBO_DETAIL_ROLE)
        else:
            combo.addItem("New Prefix", userData="__new__")
        combo.addItem("Browse for Prefix…", userData="__browse__")
        # path → source row id, for the Add-flow Proton pre-fill (owner lookup
        # without re-resolving prefixes). Only NAGO rows (games + owned tools)
        # are mapped — Steam/browsed entries have no NAGO Proton to inherit.
        self._prefix_row_by_path: dict[str, int] = {}

        my_id = self.game.get("id") if self.game else None
        try:
            con = db_con()
            cur = con.execute(
                "SELECT id, name, exe_path, game_type, is_tool, prefix_owned FROM games "
                "WHERE game_type IN ('proton','gog','steam')"
            )
            rows = cur.fetchall()
            con.close()
        except Exception as e:
            _NAGOLog.session(f"[prefix-dropdown] failed to read games: {e}")
            rows = []

        nago_games, tool_rows, steam_rows = [], [], []
        for rid, name, exe_path, gtype, is_tool_flag, prefix_owned_flag in rows:
            if my_id is not None and rid == my_id:
                continue
            if gtype == "steam":
                steam_rows.append((rid, name or "", exe_path or ""))
            elif is_tool_flag:
                # Only list tools that own their prefix. A tool that's itself
                # a reference would resolve to whatever IT points at, so its
                # label would promise one thing and deliver another — skip it
                # here; its actual owner (a game, or another owned tool) is
                # already listed in its own right.
                if prefix_owned_flag:
                    tool_rows.append((rid, name or ""))
            else:
                nago_games.append((rid, name or ""))

        nago_games.sort(key=lambda t: t[1].casefold())
        tool_rows.sort(key=lambda t: t[1].casefold())
        steam_rows.sort(key=lambda t: t[1].casefold())

        def _resolve_row_prefix(rid: int) -> "Path | None":
            try:
                con2 = db_con()
                cur2 = con2.execute("SELECT * FROM games WHERE id=?", (rid,))
                r = cur2.fetchone()
                cols = [d[0] for d in cur2.description] if r else []
                con2.close()
            except Exception:
                return None
            if not r:
                return None
            row_dict = dict(zip(cols, r))
            return resolve_prefix(row_dict, persist=False)

        if nago_games:
            combo.insertSeparator(combo.count())
            for rid, name in nago_games:
                pfx = _resolve_row_prefix(rid)
                if pfx:
                    combo.addItem(name, userData=str(pfx))
                    self._prefix_row_by_path[str(pfx)] = rid
        if tool_rows:
            combo.insertSeparator(combo.count())
            for rid, name in tool_rows:
                pfx = _resolve_row_prefix(rid)
                if pfx:
                    combo.addItem(name, userData=str(pfx))
                    self._prefix_row_by_path[str(pfx)] = rid
        if steam_rows:
            combo.insertSeparator(combo.count())
            for rid, name, appid in steam_rows:
                pfx = resolve_steam_prefix(appid)
                if pfx:
                    label = f"{name} ({appid})" if appid else name
                    combo.addItem(label, userData=str(pfx))

        # Pre-select the current prefix if this tool already references one.
        # NOT validated here — a since-deleted referenced prefix should still
        # show what it pointed at rather than silently vanishing. If it matches
        # a listed row it selects that; otherwise it's surfaced as a bottom
        # "Custom:" item. Both paths go through the same helper the interactive
        # Browse handler uses, so placement stays consistent.
        cur_override = (self.game.get("prefix_path") or "").strip() if self.game else ""
        cur_owned = bool(int(self.game.get("prefix_owned", 1) or 0)) if (
            self.game and self.game.get("prefix_owned") is not None) else True
        if cur_override and not cur_owned:
            idx = self._add_or_select_custom_prefix(cur_override)
            combo.setCurrentIndex(idx)
            self._prefix_combo_prev_index = idx
        else:
            combo.setCurrentIndex(0)
            self._prefix_combo_prev_index = 0
        combo.blockSignals(False)

    def _find_combo_index_by_path(self, path_str: str):
        """Return the index of an existing combo item whose stored path is the
        SAME folder as path_str (resolved — so trailing slashes, symlinks and
        '.' segments don't create phantom duplicates), or None. Skips the
        __new__/__browse__ action sentinels."""
        combo = self._prefix_combo
        try:
            target = Path(path_str).expanduser().resolve()
        except Exception:
            target = None
        for i in range(combo.count()):
            d = combo.itemData(i)
            if not isinstance(d, str) or d in ("__new__", "__browse__"):
                continue
            if d == path_str:
                return i
            if target is not None:
                try:
                    if Path(d).expanduser().resolve() == target:
                        return i
                except Exception:
                    continue
        return None

    def _add_or_select_custom_prefix(self, path_str: str) -> int:
        """If path_str already matches a listed item (any group, or a prior
        custom entry), return that item's index — no duplicate. Otherwise append
        it as a bottom 'Custom:' item under a single separator and return its new
        index. Caller sets currentIndex; signals should already be blocked."""
        existing = self._find_combo_index_by_path(path_str)
        if existing is not None:
            return existing
        combo = self._prefix_combo
        if not getattr(self, "_prefix_has_custom", False):
            combo.insertSeparator(combo.count())
            self._prefix_has_custom = True
        label = f"Custom: {Path(path_str).name or path_str}"
        combo.addItem(label, userData=path_str)
        return combo.count() - 1

    def _on_prefix_combo_changed(self, idx: int):
        data = self._prefix_combo.itemData(idx)
        if data == "__browse__":
            chosen = QFileDialog.getExistingDirectory(
                self, "Select existing Wine prefix folder",
                str(get_prefixes_root()))
            if not chosen:
                self._prefix_combo.blockSignals(True)
                self._prefix_combo.setCurrentIndex(self._prefix_combo_prev_index)
                self._prefix_combo.blockSignals(False)
                self._update_prefix_hint()
                return
            # Soft-validate: catch the common fat-finger (picking the install
            # folder or a parent dir instead of the pfx). Not a hard block —
            # user can override for a legit non-standard layout.
            if not is_wine_prefix(chosen):
                proceed = NAGOMessageBox.question(
                    self, "Doesn't look like a Wine prefix",
                    f"{chosen}\n\nThis folder has no drive_c/ or system.reg, so "
                    f"it's probably not a Wine prefix. Use it anyway?"
                ) == QMessageBox.StandardButton.Yes
                if not proceed:
                    self._prefix_combo.blockSignals(True)
                    self._prefix_combo.setCurrentIndex(self._prefix_combo_prev_index)
                    self._prefix_combo.blockSignals(False)
                    self._update_prefix_hint()
                    return
            # If it's already listed (a game/tool/steam prefix, or a prior
            # custom pick), switch to that item instead of adding a duplicate.
            self._prefix_combo.blockSignals(True)
            new_idx = self._add_or_select_custom_prefix(chosen)
            self._prefix_combo.setCurrentIndex(new_idx)
            self._prefix_combo.blockSignals(False)
            self._prefix_combo_prev_index = new_idx
            self._update_prefix_hint()
            return
        self._prefix_combo_prev_index = idx
        # Add-Tool convenience: selecting an existing NAGO row's prefix
        # pre-fills the Proton selector with the owner's Proton — sensible
        # default, fully editable, no lock, launch path untouched. Add-only
        # (Edit keeps the row's own saved Proton). Skipped when the owner has
        # no explicit Proton (empty = config default; pre-filling would
        # misrepresent it as a pinned GE choice).
        if (self._entity == "tool" and not self.game
                and isinstance(data, str)
                and data in getattr(self, "_prefix_row_by_path", {})):
            try:
                _con = db_con()
                _row = _con.execute("SELECT proton_path FROM games WHERE id=?",
                                    (self._prefix_row_by_path[data],)).fetchone()
                _con.close()
                _owner_proton = (_row[0] or "").strip() if _row else ""
                if _owner_proton:
                    self.proton_selector._set_current(_owner_proton)
            except Exception as _e:
                _NAGOLog.session(f"[prefix-dropdown] proton pre-fill failed: {_e}")
        self._update_prefix_hint()

    def _dialog_prefix_override(self) -> str:
        """The prefix the Tool dropdown currently points at, if it overrides
        the saved/temp one; "" otherwise. Read live, so an unsaved dropdown
        change is honoured by Run in Prefix / Winecfg / Winetricks — they act
        on what the dialog shows, matching what Save will pin.

          • an existing row's or browsed prefix → that path
          • "New Prefix" on an Edit of a tool that currently SHARES a prefix →
            the tool's own canonical path, which is exactly what Save reverts it
            to (see _edit_game)
          • anything else (games, "New Prefix" in Add, an owned tool) → ""
        """
        if self._entity != "tool" or not hasattr(self, "_prefix_combo"):
            return ""
        data = self._prefix_combo.currentData()
        if data in (None, "__browse__"):
            return ""
        if data == "__new__":
            gid = self.game.get("id") if self.game else None
            if gid and self.game.get("prefix_owned") is not None \
                    and not int(self.game.get("prefix_owned") or 0):
                _nm = self.name_input.toPlainText().strip() or self.game.get("name", "")
                return str(derive_prefix_path(_nm, gid))
            return ""
        return str(data)

    def _update_prefix_hint(self):
        """Explain the selection as a tooltip on the combo itself (was an
        always-visible hint label below it — removed to reclaim dialog space)."""
        if not hasattr(self, "_prefix_combo"):
            return
        data = self._prefix_combo.currentData()
        if (data == "__new__" or data is None) and getattr(self, "_prefix_first_is_own", False):
            self._prefix_combo.setToolTip(
                f"This {_util}'s own prefix — deletable from its context menu.")
        elif data == "__new__" or data is None:
            self._prefix_combo.setToolTip(
                f"Creates its own prefix — deletable later from this {_util}'s context menu.")
        else:
            self._prefix_combo.setToolTip(
                "Shares this existing prefix — NAGO won't create or delete it "
                f"for this {_util}.")

    def _browse_gog_exe(self):
        """GOG Browse button: pick file → run path scan immediately.
        Starts at the current gog exe's directory when valid."""
        _cur = self.gog_exe_input.text().strip()
        if _cur and Path(_cur).is_file():
            start_dir = str(Path(_cur).parent)
        else:
            _root_inp = getattr(self, "_install_dir_input", None)
            _root = _root_inp.text().strip() if _root_inp else ""
            if _root and Path(_root).is_dir():
                start_dir = _root
            else:
                start_dir = self.config.get("last_browse_dir", str(Path.home()))
        path, _ = QFileDialog.getOpenFileName(self, "Select GOG Executable", start_dir)
        if not path:
            return
        self.config["last_browse_dir"] = str(Path(path).parent)
        merge_save_config({"last_browse_dir": self.config["last_browse_dir"]})
        self.gog_exe_input.setText(path)
        self._on_gog_browse_path_changed(path)

    def _on_gog_browse_path_changed(self, path: str):
        """GOG Browse: path entered → scan for GOG markers, update name, trigger
        umu search. _gog_browse_hint now mirrors exe_hint's own found/not-found
        convention (always shown, per-field); the 'which store did we detect'
        message moved to the card header's _store_hint_widget — the single
        place that now reports a detected store regardless of which Browse
        field triggered it or whether the runner type ends up switching (see
        _scan_exe_for_store, which reaches this same function when GOG markers
        are found while browsing under Proton)."""
        self._auto_populate_install_dir(path)
        if not path:
            self._gog_browse_name = ""
            self._set_store_hint("")
            return
        result = scan_install_dir_for_store(path)
        _guess = result["name"] or name_from_path(path, _find_install_dir(path))
        self._autofill_name(_guess)
        self._gog_browse_name = _guess
        self._set_store_hint("✓ GOG install detected" if result["store"] == "gog" else "")


    def _winetricks_supported(self) -> bool:
        """True if the currently selected Proton supports umu's winetricks verb.
        Plain Valve Proton (steamapps/common) does not — see proton_supports_winetricks."""
        try:
            return proton_supports_winetricks(self.proton_selector.selected_path())
        except Exception:
            return True  # never wrongly block on an unexpected error

    # ── FSR version detection ──────────────────────────────────────────────


    def _run_fsr_scan(self) -> None:
        """Scan the game's files for upscaler DLLs in a background thread and
        show the result in the Upscaling header. Edit flow, Proton/GOG only."""
        lbl = getattr(self, "_fsr_detect_lbl", None)
        if lbl is None or not self.game or not self.game.get("id"):
            return
        gt = (self.game.get("game_type") or "").lower()
        install_dir = (self.game.get("install_dir") or "").strip()
        extra = []
        if gt == "steam":
            # exe_path holds the app ID. Folder: the saved install_dir (set
            # from the appmanifest when the entry was added), else resolved
            # from the appmanifest now. The appmanifest itself is watched
            # as the update signal.
            appid = (self.game.get("exe_path") or "").strip()
            if not (install_dir and Path(install_dir).is_dir()):
                install_dir = _resolve_game_folder(self.game)
            if not install_dir or not Path(install_dir).is_dir():
                lbl.setVisible(False)
                return
            exe = ""
            _man = Path(install_dir).parent.parent / f"appmanifest_{appid}.acf"
            if appid and _man.is_file():
                extra.append(str(_man))
        else:
            exe = ""
            if hasattr(self, "exe_input"):
                exe = self.exe_input.text().strip()
            exe = exe or (self.game.get("exe_path") or "").strip()
            if gt not in ("proton", "gog") or not exe or not Path(exe).exists():
                lbl.setVisible(False)
                return
        gid = self.game.get("id")
        token = object()
        self._fsr_scan_token = token
        bridge = getattr(self, "_fsr_bridge", None)
        if bridge is None:
            bridge = self._fsr_bridge = _UpscalerScanBridge(self)
            bridge.done.connect(self._on_fsr_scan_done)

        def _work():
            try:
                res = _upscaler_scan_cached(gid, exe, install_dir=install_dir,
                                            extra_watch=extra)
            except Exception as e:
                _NAGOLog.session(f"[upscaler] scan failed for {exe}: {e}")
                res = []
            try:
                bridge.done.emit(token, res)
            except RuntimeError:
                pass        # dialog closed while scanning
        threading.Thread(target=_work, daemon=True).start()

    def _on_fsr_scan_done(self, token, res) -> None:
        import html
        if token is not getattr(self, "_fsr_scan_token", None):
            return          # a newer scan (exe changed) is in flight
        lbl = getattr(self, "_fsr_detect_lbl", None)
        if lbl is None:
            return
        # Only the technology name is coloured, in its brand's colour (AMD
        # red, NVIDIA green, Intel blue; OptiScaler amber as the one warning);
        # versions and extras stay neutral so the line reads as information,
        # not status. The old green "upgrade relevant" highlight is gone — the
        # text itself says when the FSR 4 upgrade applies.
        brand = {"FSR": _t("#f05454", "#d42a2a"),
                 "DLSS": _t("#76b900", "#4f8a00"),
                 "XeSS": _t("#3b9cff", "#0068b5"),
                 "OptiScaler": _t("#fbbf24", "#92400e")}
        plain = _t("#a1a1aa", "#52525b")
        sep = f'<span style="color:{_t("#52525b", "#a1a1aa")};"> | </span>'
        head = f'<span style="color:{_t("#71717a", "#a1a1aa")};">Game supports:&nbsp;&nbsp;</span>'

        def _frag(text):
            name, _sp, rest = text.partition(" ")
            if name in brand:
                out = f'<span style="color:{brand[name]};">{html.escape(name)}</span>'
                if rest:
                    out += f'<span style="color:{plain};"> {html.escape(rest)}</span>'
                return out
            return f'<span style="color:{plain};">{html.escape(text)}</span>'

        if res:
            body = sep.join(_frag(text) for text, _tone in res)
        else:
            head = ""
            body = (f'<span style="color:{plain};">'
                    f'No built-in upscalers found</span>')
        lbl.setTextFormat(Qt.TextFormat.RichText)
        # 13 px — the fieldHint 11 px was too small to read at a glance.
        lbl.setStyleSheet("font-size: 13px;")
        lbl.setText(head + body)
        lbl.setVisible(True)

    def _opti_setting_from_ui(self) -> str:
        """The optiscaler_dll value the controls stand for ('' when off)."""
        if not (getattr(self, "_opti_cb", None) and self._opti_cb.isChecked()):
            return ""
        asi = self._opti_asi_cb.isChecked()
        sel = self._opti_dll_combo.currentData() or ""
        return make_opti_setting("asi" if asi else "dll",
                                 "" if asi else (sel if sel != "asi" else self._opti_last_dll),
                                 self._opti_loader_combo.currentData() or "auto",
                                 self._opti_patcher_cb.isChecked())

    def _opti_plan_from_ui(self) -> "dict | None":
        if not self.game:
            return None
        exe = (self._current_exe_from_ui() if hasattr(self, "_current_exe_from_ui")
               else "") or (self.game.get("exe_path") or "").strip()
        setting = self._opti_setting_from_ui()
        if not (exe and setting):
            return None
        try:
            return optiscaler_plan(dict(self.game, exe_path=exe), setting)
        except Exception:
            return None

    def _opti_override_name(self) -> str:
        """The DLL name (no '.dll') OptiScaler's run adds to WINEDLLOVERRIDES:
        OptiScaler's own name, or the ASI loader's."""
        if not self._opti_asi_cb.isChecked():
            sel = self._opti_dll_combo.currentData() or ""
            return sel[:-4] if sel.endswith(".dll") else ""
        plan = self._opti_plan_from_ui()
        want = self._opti_loader_combo.currentData() or "auto"
        name = (plan or {}).get("loader") or (want if want != "auto" else "dinput8.dll")
        return name[:-4] if name else ""

    def _refresh_opti_dll_states(self) -> None:
        """The lines under OptiScaler's picker: what a launch would do (ASI
        loader found / NAGO's goes in as …), and warnings — not installed yet,
        or the game folder already has a file of that name (NAGO never
        replaces a game's own file, so OptiScaler would be skipped)."""
        combo = getattr(self, "_opti_dll_combo", None)
        lbl = getattr(self, "_opti_warn_lbl", None)
        cb = getattr(self, "_opti_cb", None)
        if combo is None or lbl is None or cb is None:
            return
        on = cb.isChecked()
        asi = self._opti_asi_cb.isChecked()
        combo.setEnabled(on and not asi)
        self._opti_asi_cb.setEnabled(on)
        self._opti_loader_combo.setEnabled(on and asi)
        self._opti_patcher_cb.setEnabled(on)
        has_id = bool(self.game and self.game.get("id"))
        for b in (self._opti_ini_edit_btn, self._opti_ini_reset_btn):
            b.setEnabled(on and has_id)
        msg, info = "", ""
        if on:
            if not get_optiscaler_version():
                msg = "OptiScaler isn't installed yet — Settings → Tools → OptiScaler."
            else:
                plan = self._opti_plan_from_ui()
                if plan:
                    if asi and plan.get("loader") and not plan.get("blocker"):
                        info = (f"Via the game's {plan['loader']}"
                                if plan.get("own_loader")
                                else f"Via NAGO's {plan['loader']}")
                    if plan.get("blocker"):
                        msg = (f"{plan['blocker']}, so OptiScaler would be skipped. "
                               f"Pick a different name, or remove that file.")
                    elif asi and not plan.get("own_loader") and asi_loader_file() is None:
                        msg = ("The ASI loader isn't installed yet — Settings → Tools → "
                               "OptiScaler, press the update button.")
                if not msg and self._opti_patcher_cb.isChecked() and optipatcher_file() is None:
                    msg = ("OptiPatcher isn't installed yet — Settings → Tools → "
                           "OptiScaler, press the update button.")
        lbl.setText(msg)
        lbl.setVisible(bool(msg))
        # A warning line appearing can push the page past the dialog.
        QTimer.singleShot(0, self._fit_v2_height)
        # What the ASI choice resolves to, in As ASI's own subtitle line.
        if self._opti_asi_cb._switch:
            self._opti_asi_cb.setDescription(info if (on and asi and info)
                                             else "Load through an ASI loader")

    def _on_opti_ini_edit(self) -> None:
        gid = (self.game or {}).get("id")
        if not gid:
            return
        ini = optiscaler_game_ini(gid)
        if ini is None:
            NAGOMessageBox.warning(self, "OptiScaler", "Install OptiScaler first — "
                                   "Settings → Tools → OptiScaler.")
            return
        try:
            subprocess.Popen(["xdg-open", str(ini)])
        except OSError as e:
            NAGOMessageBox.warning(self, "OptiScaler", f"Couldn't open {ini}:\n{e}")

    def _on_opti_ini_reset(self) -> None:
        gid = (self.game or {}).get("id")
        if not gid:
            return
        if NAGOMessageBox.question(
                self, "Reset OptiScaler settings",
                "Forget this game's OptiScaler settings? The next run starts "
                "from OptiScaler's defaults.") != QMessageBox.StandardButton.Yes:
            return
        err = optiscaler_reset_ini(gid)
        if err:
            NAGOMessageBox.warning(self, "OptiScaler", err)

    def _sync_winetricks_for_proton(self):
        """Enable/disable the Winetricks button based on the selected Proton.

        winetricks needs a protonfixes-bundling build (UMU/GE/CachyOS/EM/etc.); plain
        Valve Proton makes `umu-run winetricks` fail or hang. We only ever ADD a
        Proton-based block on top of the existing prefix-existence gating — we never
        force-enable, so a button disabled because the prefix doesn't exist yet stays
        disabled. Winecfg is untouched: it's a Wine builtin present in every Proton.
        """
        btn = getattr(self, "_winetricks_btn", None)
        if btn is None:
            return
        if self._winetricks_supported():
            # Capable Proton: restore the standard tooltip. Leave enabled-state alone —
            # prefix-existence logic owns that. Only clear a Proton-block tooltip.
            if btn.toolTip().startswith("Winetricks needs"):
                btn.setToolTip("Run Winetricks GUI")
                # If a prefix exists (button would otherwise be usable), re-enable.
                if self.game.get("id") or (self._tmp_prefix_path and self._tmp_prefix_path.exists()):
                    btn.setEnabled(True)
        else:
            btn.setEnabled(False)
            btn.setToolTip(
                "Winetricks needs GE-Proton, UMU-Proton, or another protonfixes build.\n"
                "Plain Valve Proton (Steam's Proton Experimental / 9.0 / Hotfix) isn't supported\n"
                "— umu can't run winetricks against it. Switch Proton to use this."
            )

    def _get_prefix_tool_env(self) -> tuple[dict, str, str]:
        """
        Build the umu environment for running Winetricks or Winecfg against this
        game's prefix THROUGH umu — the same path the game itself launches by.
        Returns (env, umu_bin, error_message). If error_message is non-empty, abort.

        We pass the TOP-LEVEL prefix as WINEPREFIX; umu/Proton create and use the
        'pfx' subdirectory themselves, exactly as at launch. No /pfx adjustment here
        (that was only needed when these tools ran via raw wine).

        Works for both saved games (uses DB prefix path) and unsaved Add Game
        dialogs (uses self._tmp_prefix_path created by Run in Prefix).
        """
        from .library_page import LibraryPage  # late import: library_page imports this module
        # Prefix resolution is identical either way — WINEPREFIX means the same
        # thing to plain Wine as it does to Proton — so it happens before the
        # umu/native fork, not duplicated inside it.
        game_id = self.game.get("id")
        _dlg_override = self._dialog_prefix_override()

        if game_id or _dlg_override:
            pfx, _pfx_err = prepare_prefix_for_run(self.game, override=_dlg_override)
            if _pfx_err:
                return {}, "", _pfx_err
        elif self._tmp_prefix_path and self._tmp_prefix_path.exists():
            pfx = str(self._tmp_prefix_path)
        else:
            return {}, "", "Run an executable in the prefix first to create it."

        # Winetricks/Winecfg run under umu's default verb (protonfixes needs
        # it), which waits for the prefix to go idle — with a game running in
        # it the tool never opens and the button spins forever. Say so instead.
        _busy_with = _nago_entries_running_in_prefix(pfx)
        if _busy_with:
            return {}, "", (f"{', '.join(_busy_with)} "
                            f"{'is' if len(_busy_with) == 1 else 'are'} running in this "
                            f"prefix.\n\nClose {'it' if len(_busy_with) == 1 else 'them'} "
                            f"first — Winetricks and Winecfg can't open while the "
                            f"prefix is in use.")

        # Deleted pinned build → same fallback as a launch.
        proton_path_str = resolve_proton_value(
            self.proton_selector.selected_path(), self.config)[0]

        # System Wine fork — Tools only, same sentinel as the launch path.
        # The returned "exec_bin" is winecfg's own runner either way (umu_bin
        # normally, wine_bin here), so _run_winecfg needs no change at all —
        # it just wraps whatever comes back. Winetricks is the one caller that
        # DOES branch on this, because a native winetricks script must run
        # directly (it invokes wine itself) rather than being wrapped BY wine
        # the way winecfg is — see the is_native check in _run_winetricks.
        if proton_path_str == SYSTEM_WINE_SENTINEL:
            _sw = find_system_wine()
            if not _sw:
                return {}, "", (f"This {_util} is set to System Wine, but no 'wine' "
                                "binary was found on PATH.\n\nInstall Wine via "
                                "your package manager.")
            env = os.environ.copy()
            env["WINEPREFIX"] = pfx
            raw_env = self.env_vars_input.text().strip()
            if raw_env:
                # Filtered: a user WINEPREFIX/PROTONPATH here would point the
                # tool at a prefix NAGO isn't tracking. See apply_user_env().
                apply_user_env(env, LibraryPage._parse_env_vars(raw_env))
            return env, _sw["wine"], ""

        umu_bin = find_umu_run()
        if not umu_bin:
            return {}, "", ("umu-launcher is required to run Winetricks/Winecfg "
                            "against a Proton prefix.\n\nInstall it from "
                            "Settings → Tools.")

        # Resolve the Proton selection to a directory (umu's PROTONPATH wants a dir,
        # not the 'proton' script). Same logic as _launch_game / _run_exe_in_prefix.
        proton_arg = ""
        if proton_path_str in (UMU_DEFAULT_SENTINEL, "GE-Proton"):
            # Auto options pass straight through; build_umu_env interprets them.
            proton_arg = proton_path_str
        elif proton_path_str:
            p = Path(proton_path_str).resolve()
            if p.is_file() and p.name == "proton":
                proton_arg = str(p.parent)
            elif p.is_dir():
                proton_arg = str(p)
            else:
                proton_arg = proton_path_str
        if not proton_arg:
            proton_arg = "GE-Proton"

        env = build_umu_env(
            os.environ.copy(),
            wineprefix=pfx,
            proton_path=proton_arg,
            game_id="",   # empty → build_umu_env omits GAMEID → umu defaults to umu-default (same convention as game launches)
            store="",
            # disable_protonfixes MUST stay False here: umu's winetricks
            # integration is implemented by protonfixes itself — setting
            # PROTONFIXES_DISABLE=1 on this path kills winetricks outright.
        )

        # Apply per-game env vars from the dialog (DXVK_HUD, MANGOHUD, PROTON_LOG, etc.)
        raw_env = self.env_vars_input.text().strip()
        if raw_env:
            # Filtered — see apply_user_env(). WINEPREFIX/PROTONPATH here would
            # send winetricks/winecfg at a different prefix than NAGO tracks.
            apply_user_env(env, LibraryPage._parse_env_vars(raw_env))

        return env, umu_bin, ""

    def _run_winetricks(self):
        if not self._winetricks_supported():
            NAGOMessageBox.warning(
                self, "Winetricks Not Supported",
                "The selected Proton (plain Valve Proton) doesn't support winetricks "
                "through umu.\n\nSwitch to GE-Proton, UMU-Proton, or another "
                "protonfixes-based build, then try again."
            )
            return
        wt_bin = find_winetricks()
        if not wt_bin:
            NAGOMessageBox.warning(self, "Winetricks Not Found",
                                "winetricks was not found.\n\n"
                                "Install it from Settings → Winetricks, or via your package manager:\n"
                                "  Fedora:        sudo dnf install winetricks\n"
                                "  Arch/Manjaro:  sudo pacman -S winetricks\n"
                                "  Ubuntu/Debian: sudo apt install winetricks")
            return
        env, umu_bin, err = self._get_prefix_tool_env()
        if err:
            NAGOMessageBox.warning(self, "Cannot Run Winetricks", err)
            return

        # Disable button while running
        self._winetricks_btn.setEnabled(False)
        self._winetricks_spinner = _ButtonSpinner(self._winetricks_btn)
        self._winetricks_spinner.start()

        # Write header to Winetricks log
        _ts = _fmt_stamp(datetime.datetime.now())
        for _hl in ["=" * 64, f"WINETRICKS (GUI)  {_ts}", "=" * 64]:
            _NAGOLog.winetricks(_hl)
            _winetricks_bridge.line_ready.emit(_hl)

        # Run winetricks through umu so it uses the same Proton prefix the game
        # does — UNLESS System Wine is selected, in which case umu_bin above is
        # actually the wine binary (see _get_prefix_tool_env), and winetricks
        # must run unwrapped: it's a Linux script that calls wine itself via
        # WINEPREFIX (already set in env) and PATH, so wrapping it WITH wine
        # would try to run the script as a Windows program.
        if self.proton_selector.selected_path() == SYSTEM_WINE_SENTINEL:
            cmd = [wt_bin, "--gui"]
        else:
            cmd = [umu_bin, wt_bin, "--gui"]

        class _WinetricksGUIWorker(_NAGOThread):
            finished_ok = pyqtSignal()
            failed      = pyqtSignal(str)

            def __init__(self, cmd, env):
                super().__init__()
                self._cmd = cmd
                self._env = env

            def run(self):
                try:
                    proc = subprocess.Popen(
                        self._cmd,
                        env=self._env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        errors="replace",
                    )
                    for line in proc.stdout:
                        stripped = line.rstrip()
                        _NAGOLog.winetricks(stripped)
                        _winetricks_bridge.line_ready.emit(stripped)
                    proc.wait()
                    self.finished_ok.emit()
                except Exception as e:
                    self.failed.emit(str(e))

        worker = _WinetricksGUIWorker(cmd, env)

        def _on_done():
            try:
                self._winetricks_spinner.stop()
                self._winetricks_btn.setEnabled(True)
                _footer = f"--- winetricks GUI closed ---"
                _NAGOLog.winetricks(_footer)
                _winetricks_bridge.line_ready.emit(_footer)
            except RuntimeError:
                pass

        def _on_failed(err: str):
            try:
                self._winetricks_spinner.stop()
                self._winetricks_btn.setEnabled(True)
                NAGOMessageBox.warning(self, "Winetricks Error", err)
            except RuntimeError:
                pass

        worker.finished_ok.connect(_on_done)
        worker.failed.connect(_on_failed)
        worker.finished.connect(worker.deleteLater)
        worker.start()
        self._winetricks_worker = worker  # keep reference


    def _run_winecfg(self):
        env, umu_bin, err = self._get_prefix_tool_env()
        if err:
            NAGOMessageBox.warning(self, "Cannot Run Winecfg", err)
            return

        # Spin the button while umu initializes the prefix and winecfg is open.
        # umu-run blocks until winecfg is closed, so we run it in a worker and
        # spin until it exits — giving feedback during the (sometimes slow) first
        # init / Proton download, and showing the tool is active while open.
        self._winecfg_btn.setEnabled(False)
        self._winecfg_spinner = _ButtonSpinner(self._winecfg_btn)
        self._winecfg_spinner.start()

        class _WinecfgWorker(_NAGOThread):
            done = pyqtSignal(str)   # error string, "" on success

            def __init__(self, umu_bin, env):
                super().__init__()
                self._umu_bin = umu_bin
                self._env     = env

            def run(self):
                try:
                    proc = subprocess.Popen([self._umu_bin, "winecfg"], env=self._env)
                    proc.wait()
                    self.done.emit("")
                except Exception as e:
                    self.done.emit(str(e))

        worker = _WinecfgWorker(umu_bin, env)

        def _on_done(err: str):
            try:
                self._winecfg_spinner.stop()
                self._winecfg_btn.setEnabled(True)
                if err:
                    NAGOMessageBox.warning(self, "Winecfg Error", err)
            except RuntimeError:
                pass  # dialog closed while running

        worker.done.connect(_on_done)
        worker.finished.connect(worker.deleteLater)
        worker.start()
        self._winecfg_worker = worker  # keep a reference so it isn't GC'd mid-run

    def _set_prefix_run_button_state(self, button, running: bool):
        """Toggle a run-in-prefix-style button between idle and running/Stop
        visual state. Shared by the small icon-only _run_in_prefix_btn and the
        labeled exe-card _exe_browse_btn (Install mode, doubling as the old
        Run Installer button) so both can drive the same _run_exe_in_prefix
        engine without duplicating the icon/tooltip/text logic per call site.
        Detects which kind of button it is by whether it currently has text
        (icon-only buttons never do)."""
        if button is getattr(self, "_exe_browse_btn", None):
            self._v2a_lock_for_installer(running)
        _is_labeled = bool(button.text())
        _icon_size = 18 if _is_labeled else 22
        if running:
            button.setIcon(ph_icon("x-circle", _icon_size))
            if _is_labeled:
                button.setText("  Stop")
                button.setToolTip("Stop — force-terminate this installer run")
            else:
                button.setToolTip("Stop — force-terminate this run")
        else:
            button.setIcon(ph_icon("file-archive", _icon_size))
            if _is_labeled and button is getattr(self, "_run_in_prefix_btn", None):
                button.setText("  Run in prefix")
                button.setToolTip(
                    "Run executable in prefix — install software (e.g. Ubisoft Connect)\ninto this game's Wine prefix")
            elif _is_labeled:
                button.setText("  Run installer")
                button.setToolTip(
                    f"Run a Windows installer (.exe/.msi) inside this {self._noun}'s prefix. "
                    "Files need to land under your home folder to be visible afterward."
                )
            else:
                button.setToolTip(
                    "Run executable in prefix — install software (e.g. Ubisoft Connect)\ninto this game's Wine prefix"
                )

    def _v2a_lock_for_installer(self, running: bool):
        """Add flow: while an installer runs from the exe row, lock what would
        leave Run installer — the Installed / Run installer switch and the
        other runner tabs. Leaving mid-run relabels the Stop button as
        Browse… and the installer's result lands in a mode that no longer
        expects it."""
        if not getattr(self, "_add_v2", False) or not hasattr(self, "_v2a_mode"):
            return
        # A sync call with running=False must not unlock under a live run;
        # only the worker's own done/failed/cancelled handlers end it (they
        # clear _run_in_prefix_worker first).
        _w = getattr(self, "_run_in_prefix_worker", None)
        locked = running or (_w is not None and _w.isRunning())
        # Only the way out greys: the chosen "Run installer" stays readable
        # (a click on the chosen segment changes nothing).
        for _i in range(2):
            _mb = self._v2a_mode.button(_i)
            _off = locked and _i != self._v2a_mode.current()
            _mb.setEnabled(not _off)
            _mb.setCursor(Qt.CursorShape.ArrowCursor if _off
                          else Qt.CursorShape.PointingHandCursor)
        _btn_for = {b.property("runnerValue"): b for b in self._runner_btns}
        for _k, _it in self._v2a_nav.items():
            if _k == "proton":
                continue
            # Unlock back to the tab's own rule: Import stays off when no
            # launcher was found.
            _b = _btn_for.get(_k)
            _it.setEnabled(not locked and (_b is None or _b.isEnabled()))

    @staticmethod
    def _prefix_log_line(msg: str) -> None:
        """One line into the Run in Prefix log tab (buffer + live view)."""
        _NAGOLog.prefix_run(msg)
        _prefix_run_bridge.line_ready.emit(msg)

    def _flip_install_to_browse(self, exe_path: str):
        """Switch the Add-flow Proton card from Install to Browse mode and
        adopt exe_path as the entry's program — the same post-pick plumbing a
        hand-browsed exe gets. Shared by the installer-vs-game classifier
        (confident 'game' verdict) and the unknown-exe soft-gate dialog
        ('Use as Program' choice) so the two paths can't drift."""
        self._proton_install_mode = "browse"
        self._browse_exe_stash = ""  # new path takes over; don't restore old stash
        if self._inst_options_row is not None:
            self._inst_options_row.setVisible(False)
        self._sync_exe_browse_btn_state()
        self._active_exe_input().setText(exe_path)
        # Without this the install_dir field sat empty until the save-time
        # fallback filled it (worked, but looked broken in the UI).
        self._auto_populate_install_dir(exe_path)
        self._scan_exe_for_store(exe_path)

    def _run_exe_in_prefix(self, button=None):
        """
        Pick an arbitrary .exe and run it inside this game's Wine prefix using
        umu + the game's configured Proton version. Useful for installing software
        (e.g. Ubisoft Connect) into the prefix before the game itself is run, and
        reused as-is by the exe card's doubled Browse/Install button (Install
        mode) in the Add flow — same engine, same temp-prefix-then-rename-on-
        save behavior, just a different button driving the visual
        running/idle state via the `button` param.

        Works for both saved games (uses the real game id/name prefix) and
        unsaved Add Game dialogs (creates a NewGame_<timestamp> prefix that is
        renamed to the real slug_id path once the game is saved).

        While a run is in progress, the same button doubles as Stop — clicking
        it calls terminate_now() on the active worker instead of opening the
        file picker again. Only one run-in-prefix operation is ever in flight
        at a time, regardless of which button started it.
        """
        from .library_page import LibraryPage  # late import: library_page imports this module
        btn = button or self._run_in_prefix_btn
        try:
            _worker_running = (self._run_in_prefix_worker is not None and
                               self._run_in_prefix_worker.isRunning())
        except RuntimeError:
            self._run_in_prefix_worker = None
            _worker_running = False
        if _worker_running:
            self._run_in_prefix_worker.terminate_now()
            return

        # Runner first (before the file picker): umu for Proton, the system
        # wine for System Wine entries. Uses the live selector, so an unsaved
        # runner change is honoured.
        _runner = _resolve_prefix_run_runner(
            resolve_proton_value(self.proton_selector.selected_path(), self.config)[0])
        if _runner["error"]:
            NAGOMessageBox.warning(self, _runner["error_title"], _runner["error"])
            return
        umu_bin = _runner["bin"]

        # Pick the exe — resume from last browsed location, fall back to
        # Downloads, then home (matches the exe/GOG browse pattern elsewhere).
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

        # ── Installer vs game classification ──────────────────────────────────
        # Only applies in the Add flow (no self.game) when the doubled
        # Browse/Install button is in Install mode. If the selected file looks
        # like a game rather than an installer, silently flip to Browse mode,
        # populate the exe field with the path, and bail out — no prefix run.
        if not self.game and self._exe_browse_is_install_mode():
            # Fast path: if scan_install_dir_for_store already recognises this
            # as a known store install (GOG/Epic), it's definitely a game — no
            # need to run the full heuristic classifier.
            #
            # Extra Steam signal: an exe living under a real steamapps/common
            # library with a matching appmanifest is unconditionally a game (no
            # installer ever sits inside a Steam library claimed by a manifest).
            # This closes the gap where _classify_exe returns 'unknown' for a
            # Steam game whose engine fingerprint isn't in the listed signatures
            # — additive, the heuristic and store fast-path are unchanged.
            _store_result = scan_install_dir_for_store(exe_path)
            if _store_result["store"] or steam_appid_from_exe_path(exe_path):
                _verdict = "game"
            else:
                _verdict = _classify_exe(exe_path)
            if _verdict == "game":
                self._flip_install_to_browse(exe_path)
                return
            if _verdict == "unknown":
                # Soft gate: don't blindly run an unrecognised exe as an
                # installer — a portable tool (MO2, portable launchers) would
                # just execute pointlessly in the tmp prefix, install nothing,
                # and confuse the Stage 3a diff. Confirmed installers (Passes
                # 1-3) and confirmed games never see this dialog.
                _fname = Path(exe_path).name
                _dlg = NAGOMessageBox(
                    "question", "Not an Installer?",
                    f"NAGO couldn't identify  {_fname}  as an installer.\n\n"
                    "It may be a portable app (mod manager, launcher, utility) "
                    "that doesn't need installing.\n\n"
                    "Run it as an installer into the prefix, or use it directly "
                    "as this entry's program?",
                    self,
                    buttons=("Cancel", "Use as Program", "Run as Installer"),
                    default_button="Run as Installer",
                )
                if not _dlg.exec():
                    return  # Esc / closed — treat as Cancel
                _choice = _dlg.result_label()
                if _choice == "Cancel":
                    return
                if _choice == "Use as Program":
                    self._flip_install_to_browse(exe_path)
                    return
                # "Run as Installer" → fall through to the prefix run

        # ── Resolve prefix path ───────────────────────────────────────────────
        game_id   = self.game.get("id")
        # Tool prefix dropdown's current choice (may be unsaved). An explicit
        # existing prefix wins over both the saved one and the Add-flow temp
        # prefix: installing into a temp prefix and then pinning the shared one
        # at save left the tool's exe in an orphaned folder.
        _dlg_override = self._dialog_prefix_override()

        if game_id or _dlg_override:
            # Saved entry, or an explicit prefix chosen in the dropdown —
            # same resolution as the game launch (see prepare_prefix_for_run).
            pfx, _pfx_err = prepare_prefix_for_run(self.game, override=_dlg_override)
            if _pfx_err:
                NAGOMessageBox.warning(self, "Prefix Not Available", _pfx_err)
                return
        else:
            # Unsaved game — reuse existing tmp prefix or create a new one
            if self._tmp_prefix_path and self._tmp_prefix_path.exists():
                pfx = str(self._tmp_prefix_path)
            else:
                ts = int(time.time())
                # Use whatever the user has typed in the name field; fall back to NewGame
                _dlg_name = self.name_input.toPlainText().strip()
                _slug = slugify(_dlg_name) if _dlg_name else f"NewGame_{ts}"
                _root = get_prefixes_root()
                tmp_dir = _root / f"{_slug}{PREFIX_ID_SEP}tmp{ts}"
                # Same rule as prepare_prefix_for_run: only NAGO's own default
                # prefixes folder may be created. A missing custom one is an
                # unmounted drive or a deleted folder — mkdir(parents=True)
                # used to build it on the wrong disk.
                if (not _root.is_dir()
                        and _norm_prefix_path(_root) != _norm_prefix_path(PREFIXES_PATH)):
                    NAGOMessageBox.warning(
                        self, "Prefix Not Available",
                        f"The prefixes folder isn't available:\n{_root}\n\n"
                        f"If it's on another drive, make sure the drive is mounted. "
                        f"NAGO won't create the folder itself — that could put the "
                        f"prefix on the wrong disk.")
                    return
                try:
                    _root.mkdir(parents=True, exist_ok=True)
                    tmp_dir.mkdir(exist_ok=True)
                except OSError as _me:
                    NAGOMessageBox.warning(self, "Prefix Not Available",
                                           f"Couldn't create the prefix folder:\n{tmp_dir}\n\n{_me}")
                    return
                self._tmp_prefix_path = tmp_dir
                pfx = str(tmp_dir)

        # Environment for the runner picked above (umu or system wine).
        proton_arg = _runner["proton_arg"]
        env = _prefix_run_env(_runner, pfx, exe_path)
        # Prefix already in use by a running entry → runinprefix, as on the
        # card's Run File in Prefix and the launch path.
        _busy_with = _nago_entries_running_in_prefix(pfx)
        if _busy_with and not _runner["native_wine"]:
            env["PROTON_VERB"] = "runinprefix"
            _NAGOLog.launch(f"[run-in-prefix] prefix in use by {', '.join(_busy_with)} "
                            f"— PROTON_VERB=runinprefix")
        raw_env = self.env_vars_input.text().strip()
        if raw_env:
            # Filtered — see apply_user_env(). An installer must run in the
            # prefix NAGO pinned, not one a stray env var redirects it to.
            apply_user_env(env, LibraryPage._parse_env_vars(raw_env))

        # ── Installer options ─────────────────────────────────────────────────
        _inst_scale = (self._inst_scale_cb is not None and
                       self._inst_scale_cb.isChecked() and
                       self._exe_browse_is_install_mode())
        _inst_jp    = (self._inst_jp_locale_cb is not None and
                       self._inst_jp_locale_cb.isChecked() and
                       self._exe_browse_is_install_mode())

        _pre_lines: list = []   # logged under this run's banner, below
        if _inst_jp:
            # Same variables as a launch. Proton throws LC_ALL away unless
            # HOST_LC_ALL is set (it copies HOST_LC_ALL into LC_ALL), so the
            # old LC_ALL-only installer env never fully reached Wine. System
            # Wine reads LC_ALL directly and needs the locale on the host.
            env["LANG"]     = "ja_JP.UTF-8"
            env["LANGUAGE"] = "ja_JP"
            if _runner["native_wine"]:
                env["LC_ALL"] = "ja_JP.UTF-8"
                if not host_locale_available("ja_JP.UTF-8"):
                    _pre_lines.append(
                        "[installer] [warn] ja_JP.UTF-8 isn't installed on this system — "
                        "System Wine falls back to your own locale (Fedora: "
                        "sudo dnf install glibc-langpack-ja)")
            else:
                env["HOST_LC_ALL"] = "ja_JP.UTF-8"

        # Scale: Wine LogPixels for this installer run only. Nothing to do at
        # 100% (96 DPI is Wine's default) — that used to cost two full umu
        # start-ups for nothing. An idle prefix with a user.reg is edited
        # directly (milliseconds); a brand-new or busy prefix goes through
        # the reg tool ON THE WORKER THREAD before the installer starts — it
        # used to run twice, synchronously, on this thread, freezing the
        # dialog for as long as the first run took to build the prefix.
        _worker_dpi = 0
        _direct_dpi_ok = False
        _inst_dpi_gen = None
        _logical_dpi = _installer_dpi() if _inst_scale else 96
        if _inst_scale and _logical_dpi == 96:
            _pre_lines.append("[installer] Scale: display is at 100% — nothing to change")
        elif _inst_scale:
            _inst_dpi_gen = _dpi_claim(pfx)
            _direct_dpi_ok = bool(_apply_tool_dpi_direct(pfx, _logical_dpi))
            if _direct_dpi_ok:
                _pre_lines.append(f"[installer] Scale ON — set Wine LogPixels={_logical_dpi}")
            else:
                _worker_dpi = _logical_dpi
        # Switch button into Stop mode — stays clickable so a hung installer
        # can be force-terminated (matches the wineserver -k + process-group
        # kill that Force Terminate uses for the main game launch).
        self._set_prefix_run_button_state(btn, running=True)
        self._run_in_prefix_spinner = _ButtonSpinner(btn)
        self._run_in_prefix_spinner.start()

        exe_name = Path(exe_path).name
        # Name used in the log banner — saved games use the real name; an
        # unsaved Add Game dialog uses whatever's typed in the name field
        # (matches the slug used for its tmp prefix dir above).
        _banner_name = self.game.get("name") or self.name_input.toPlainText().strip() or "Unsaved Game"

        # Stage 3a/3b detection (snapshot before, resolve after) is gated to
        # Add-flow + Install-mode (_exe_browse_is_install_mode already
        # requires `not self.game`), so running some other exe in a prefix
        # never hijacks the exe field. Both walks run on the worker thread.
        _detect_install_exe = self._exe_browse_is_install_mode()
        cwd = str(Path(exe_path).parent)
        worker = _RunInPrefixWorker(umu_bin, exe_path, env, cwd,
                                    native_wine=_runner["native_wine"],
                                    pre_dpi=_worker_dpi, pfx=pfx,
                                    detect_install=_detect_install_exe)

        def _restore_dpi_log():
            # Off the UI thread: the restore waits for the prefix to go idle,
            # and its reg-tool fallback takes seconds — this runs from Qt slots.
            if _direct_dpi_ok or worker.dpi_set_ok:
                threading.Thread(
                    target=_restore_tool_dpi,
                    args=(umu_bin, env, "", pfx, _inst_dpi_gen),
                    kwargs={"log_fn": _NAGOLog.prefix_run},
                    daemon=True).start()
                self._prefix_log_line("[installer] Scale OFF — restoring Wine LogPixels")

        def _on_done():
            self._run_in_prefix_worker = None
            _restore_dpi_log()
            try:
                self._run_in_prefix_spinner.stop()
                self._set_prefix_run_button_state(btn, running=False)
                # For unsaved games, the prefix now exists — unlock Winetricks/Winecfg.
                # Proton comes from the dialog's selector so it's always available.
                if not self.game.get("id") and self._tmp_prefix_path and self._tmp_prefix_path.exists():
                    self._winetricks_btn.setEnabled(True)
                    self._winetricks_btn.setToolTip("Run Winetricks GUI")
                    self._winecfg_btn.setEnabled(True)
                    self._winecfg_btn.setToolTip("Open Winecfg for this prefix")
                    # ...but re-apply the Proton gate: winetricks stays off for Valve Proton.
                    self._sync_winetricks_for_proton()
                # Stage 3a: the installer just finished — the worker already
                # worked out what it added; fill in the launch exe
                # (auto-fill if unambiguous, else ask).
                if _detect_install_exe:
                    self._resolve_installed_exe(pfx, worker.pre_exes, worker.pre_uninstall,
                                                result=worker.install_result)
            except RuntimeError:
                pass  # dialog closed while running
            _prefix_run_log_footer(_banner_name, _prefix_run_exit_status(worker.returncode))

        def _on_failed(err: str):
            self._run_in_prefix_worker = None
            _restore_dpi_log()
            try:
                self._run_in_prefix_spinner.stop()
                self._set_prefix_run_button_state(btn, running=False)
                NAGOMessageBox.warning(self, "Run in Prefix Failed", f"Failed to run {exe_name}:\n{err}")
            except RuntimeError:
                pass
            _prefix_run_log_footer(_banner_name, f"failed: {err}")

        def _on_cancelled():
            self._run_in_prefix_worker = None
            _restore_dpi_log()
            try:
                self._run_in_prefix_spinner.stop()
                self._set_prefix_run_button_state(btn, running=False)
                _NAGOLog.launch(f"[run-in-prefix] {exe_name} force-terminated")
            except RuntimeError:
                pass  # dialog closed while running
            _prefix_run_log_footer(_banner_name, "force-terminated")

        worker.finished_ok.connect(_on_done)
        worker.failed.connect(_on_failed)
        worker.cancelled.connect(_on_cancelled)
        # Header before start: the worker's own lines (the DPI step) belong
        # under this run's banner, not above it.
        _NAGOLog.launch(f"[run-in-prefix] {exe_name} → prefix={pfx}  proton={proton_arg}  umu={umu_bin}")
        _prefix_run_log_header(_banner_name, exe_path, pfx, proton_arg, umu_bin, raw_env,
                                share_paths=env.get("STEAM_COMPAT_LIBRARY_PATHS", ""))
        for _ln in _pre_lines:
            self._prefix_log_line(_ln)
        worker.start()
        self._run_in_prefix_worker = worker  # keep reference

    def _browse_exe(self):
        """Proton Browse button: pick exe → switch runner by file type → scan
        store markers → fire umu search. Starts where the current exe field
        points (its parent dir) so Edit re-browses open at the game, falling
        back to last_browse_dir only when the field is empty/dead."""
        # Three-step anchor: the exe file itself -> the root folder field ->
        # last_browse_dir. Step 2 covers the renamed-exe case (game update
        # renamed the binary: file dead, folder alive in the root field).
        start_dir = ""
        _cur_exe = self._active_exe_input().text().strip()
        if _cur_exe and Path(_cur_exe).is_file():
            start_dir = str(Path(_cur_exe).parent)
        if not start_dir:
            _root_inp = self._active_install_dir_input()
            _root = _root_inp.text().strip() if _root_inp else ""
            if _root and Path(_root).is_dir():
                start_dir = _root
        if not start_dir:
            start_dir = self.config.get("last_browse_dir", str(Path.home()))
        path, _ = QFileDialog.getOpenFileName(self, "Select Executable", start_dir)
        if not path:
            return
        self.config["last_browse_dir"] = str(Path(path).parent)
        merge_save_config({"last_browse_dir": self.config["last_browse_dir"]})
        self._active_exe_input().setText(path)

        # Auto-switch runner based on file type, BEFORE scanning for store
        # markers below:
        # non-.exe (sh, py, no extension) → Native
        # .exe while currently Native → Proton
        # Order matters — a runner switch fires _on_type_change, which clears
        # the detected-store hint on every switch (so a stale hint from a
        # PREVIOUS browse can't linger). Switching first means that clear
        # happens before this browse's own hint gets set below, not after —
        # otherwise a GOG/Epic install found while starting from Native had
        # its own fresh hint wiped out immediately by its own switch to Proton.
        suffix = Path(path).suffix.lower()
        if self._as_tool:
            pass  # runner locked to Proton in tool mode — no suffix auto-switch
        # WINDOWS_EXE_EXTS, not a bare ".exe" compare: .lnk is GOG's own launch
        # target (see _gog_resolve_exe step 3, which returns the shortcut), and
        # .bat/.cmd/.com turn up in older and modded installs. With an .exe-only
        # test all of those took the native branch — so a Windows file was typed
        # "native" and exec'd directly, and for a GOG install the store scan then
        # flipped type_combo to "gog" with signals blocked, leaving the pill
        # showing Native while the DB stored gog. Same set is used by the store
        # gate in _scan_exe_for_store so the two can't disagree about what
        # "Windows" means.
        # NOTE: correct classification is not the same as a successful launch —
        # wine runs .bat/.cmd via cmd.exe, but a .lnk needs `start` rather than
        # being exec'd directly, and .msi needs msiexec. Those are launch-path
        # concerns; this only decides which runner the entry is filed under.
        elif suffix not in WINDOWS_EXE_EXTS and hasattr(self, "_runner_btns"):
            for _b in self._runner_btns:
                if _b.property("runnerValue") == "native":
                    _b.setChecked(True)
                    break
        elif suffix in WINDOWS_EXE_EXTS and hasattr(self, "_runner_btns"):
            current_runner = next(
                (_b.property("runnerValue") for _b in self._runner_btns if _b.isChecked()), None
            )
            if current_runner == "native":
                for _b in self._runner_btns:
                    if _b.property("runnerValue") == "proton":
                        _b.setChecked(True)
                        break

        # Store scan: name, GOG/Epic detection, and the Steam-library takeover.
        # If the scan detected a Steam-library game and took over (switched to
        # the Steam importer), stop here — the rest of this method is Proton/
        # Native follow-up (umu search) that doesn't apply to a Steam game.
        # This call had gone missing: Browse filled no name and detected no
        # store at all — only Install mode and the mode switch still scanned.
        if self._scan_exe_for_store(path):
            return
        # ── NW.js native offer ────────────────────────────────────────────────
        # Runs AFTER the store scan so a GOG RPG Maker game still gets its
        # store hint and gog_id, and only for a Windows binary — a file already
        # heading for the Native runner needs no offer. Add-only (not self.game)
        # so editing an entry never re-prompts and silently rewrites the exe the
        # user set. Tool mode is excluded: tools are locked to Proton.
        #
        # Declining leaves everything exactly as the suffix logic set it, so
        # "No" costs nothing and the entry stays a normal Proton game.
        if (not self.game and not self._as_tool
                and suffix in WINDOWS_EXE_EXTS
                and detect_nwjs_engine(path)):
            _nw_bin = (self.config.get("nwjs_path", "") or "").strip()
            _engine = detect_nwjs_engine(path).upper()
            # Name from the containing folder, on DETECTION rather than on
            # accept: the folder name is the title in practice for RPG Maker
            # releases whichever way the prompt is answered, and nothing else
            # fills this field for a non-store game — the store scan is the
            # only autofill NAGO has, and an itch or scene release has no
            # breadcrumb. Only when empty, so typing always wins.
            _nw_guess = _tidy_folder_title(Path(path).parent.name)
            if _nw_guess:
                self._autofill_name(_nw_guess)
            if not _nw_bin or not Path(_nw_bin).is_file():
                # Named rather than silently skipped: the whole point is that
                # the user may not know this game CAN run natively.
                self._set_store_hint(f"RPG Maker {_engine} (NW.js) — set an NW.js "
                                     f"runtime in Settings \u25b8 Tools to run it natively")
            elif NAGOMessageBox.question(
                    self, "Run natively?",
                    f"This looks like an RPG Maker {_engine} game built on NW.js.\n\n"
                    f"NAGO can run it natively with your NW.js runtime instead of "
                    f"through Proton \u2014 faster, and with no Wine prefix.\n\n"
                    f"Roughly one game in five fails this way on case-sensitive "
                    f"asset paths; if it does, switch the entry back to Proton.\n\n"
                    f"Run natively via NW.js?"
                ) == QMessageBox.StandardButton.Yes:
                # Sets the flag ONLY. Earlier builds rewrote exe_path to the
                # runtime and launch_args to the game directory; that made every
                # NW.js entry share one exe_path (so the second one was rejected
                # as a duplicate), pointed the install-dir walk and ludusavi's
                # library root at the NW.js folder, and left launch_args no
                # longer the user's. The flag leaves every field as the user set
                # it and changes only what happens at launch.
                # The runner stays PROTON. An earlier build switched it to
                # Native on accept; that was wrong in three ways — Edit has no
                # runner picker at all (only a static badge), so the switch
                # silently did nothing there; a Native entry loses the
                # Proton page, the prefix and the Proton right-click
                # actions that the NW.js fallback needs; and it put a Windows
                # .exe on a Native runner, which is the exact combination that
                # produced Exec format error. The entry is a Proton game whose
                # launch is redirected, not a different kind of entry.
                if hasattr(self, "_use_nwjs_cb"):
                    self._use_nwjs_cb.setChecked(True)
                self._set_store_hint(f"\u2713 RPG Maker {_engine} \u2014 will run via NW.js")
                self._refresh_nwjs_pill()

        self._auto_populate_install_dir(path)
        self._run_fsr_scan()

    def _clear_exe_browse_field(self):
        """Clear the manual exe Browse field (and its found/not-found hint
        and any detected-store hint) on a genuine manual runner-picker
        click — see the .clicked connection in the runner button loop for
        why this is wired to clicked rather than toggled. Deliberately does
        NOT touch name_input: a name you already typed shouldn't vanish
        just because you're reconsidering the runner."""
        if hasattr(self, "exe_input"):
            self._active_exe_input().setText("")
        _h = self._active_exe_hint()
        _h.setText("")
        _h.setVisible(False)
        self._set_store_hint("")


    def _set_store_hint(self, text: str):
        """Single source of truth for the exe-card header's 'detected store'
        hint (e.g. 'Epic Games Store install detected', '✓ GOG install
        detected') — shared by every Browse-triggered detection path
        (Proton/Native exe browse via _scan_exe_for_store, and GOG's own
        Browse field via _on_gog_browse_path_changed) instead of each one
        toggling visibility/text on its own label in a different part of
        the card. Empty text hides the row."""
        if not hasattr(self, "_store_hint_widget"):
            return
        self._store_hint_lbl.setText(text)
        self._store_hint_widget.setVisible(bool(text))

    def _refresh_nwjs_pill(self):
        """Show the NW.js pill when THIS entry is actually wired to run through
        NW.js, and hide it otherwise.

        Derived from the live fields rather than a stored column. The three
        conditions together are what "set up for NW.js" means:
          • runner is Native (NW.js entries always are)
          • the first launch-arg token resolves to a directory
          • that directory has the MV (www/) or MZ (js/+data/) layout

        Deriving has one failure mode — hand-edit launch_args into something
        unparseable and the pill goes quiet — and that is the cheaper error
        for a label that changes nothing. A stored column would instead keep
        asserting "NW.js" after the entry was repointed somewhere else, which
        is a label that lies rather than one that abstains. Nothing launches
        differently either way.

        shlex.split so a game directory containing spaces — normal for RPG
        Maker titles — parses as one token, matching how the launch path
        itself tokenizes the field.
        """
        if not hasattr(self, "_nwjs_pill"):
            return
        _engine = ""
        try:
            _exe = self._active_exe_input().text().strip() if hasattr(self, "exe_input") else ""
            if not _exe and self.game:
                _exe = (self.game.get("exe_path") or "").strip()
            _engine = detect_nwjs_engine(_exe) if _exe else ""
            # The checkbox only exists for a game the override can apply to.
            if hasattr(self, "_use_nwjs_cb"):
                self._use_nwjs_cb.setVisible(bool(_engine))
                # Untick only when we POSITIVELY know this is not an NW.js
                # game — a non-empty exe that fails detection. An empty exe
                # means "unknown", not "no", and unticking on it would undo a
                # tick the prompt just made.
                if _exe and not _engine:
                    self._use_nwjs_cb.setChecked(False)
            # Pill reflects what will ACTUALLY run: flag ticked AND a usable
            # runtime. A ticked flag with no runtime falls back to Proton at
            # launch, so showing NW.js there would be a lie.
            if not (hasattr(self, "_use_nwjs_cb") and self._use_nwjs_cb.isChecked()
                    and nwjs_runtime_ok((load_config().get("nwjs_path", "") or "").strip())):
                _engine = ""
        except Exception:
            _engine = ""
        # Add flow only: Edit shows this as the runner badge instead (built in
        # _build from the saved row), so a second chip there would be the same
        # fact twice.
        # Edit badge tracks the same condition, live. self.game is the Edit
        # flow; the Add flow has no badge and uses the pill below instead.
        if getattr(self, "_nwjs_edit_badge", None) is not None:
            self._nwjs_edit_badge.setVisible(bool(_engine))
        if _engine:
            self._nwjs_pill.setToolTip(
                f"RPG Maker {_engine.upper()} \u2014 running through your NW.js runtime\n"
                f"instead of Proton. Runtime path: Settings \u25b8 Tools.")
        self._nwjs_pill.setVisible(bool(_engine) and not self.game)

    def _scan_exe_for_store(self, path: str):
        """Scan the install directory for store markers; auto-fill name and store."""
        # Add-only: surface found/not-found feedback in exe_hint, mirroring
        # steam_hint/gog_hint's "Found N games" wording. exe_hint only exists
        # when self.game is falsy (Add flow), so this is a no-op in Edit.
        result = scan_install_dir_for_store(path)

        # A previous Browse in this dialog may have silently flipped the entry
        # to "gog" (see below). If THIS file isn't a GOG install, flip it back
        # to the runner the pills show — otherwise Save kept "gog" and the
        # earlier file's path.
        if (not self.game and self.type_combo.currentData() == "gog"
                and getattr(self, "_gog_mode", "import") == "browse"
                and not (result["store"] == "gog"
                         and Path(path).suffix.lower() in WINDOWS_EXE_EXTS)):
            _pill = next((b.property("runnerValue") for b in self._runner_btns
                          if b.isChecked()), "proton")
            self.type_combo.blockSignals(True)
            self.type_combo.setCurrentIndex(0 if _pill == "native" else 1)
            self.type_combo.blockSignals(False)
            self._gog_mode = "import"
            self.gog_exe_input.setText("")

        # ── Steam library detection (Add flow only) ───────────────────────────
        # Steam leaves no breadcrumb in the game folder, so scan_install_dir_for_store
        # can't see it. Instead, resolve the owning appid from the steamapps/common
        # path + appmanifest. If the path is under a real Steam library AND the appid
        # is present in the user's scanned Steam list (the combo), switch to the Steam
        # importer and select that entry — a legit Steam game can only launch through
        # Steam, so running its raw exe via Proton would just bounce through Steam
        # anyway. If the appid isn't in the combo (pirated / manually-dropped copy not
        # in the real library), fall through to normal Proton handling.
        # Tool mode: never take over the dialog with the Steam importer — a
        # tool is Proton-only by definition, and the takeover would change
        # db_game_type to "steam", failing the is_tool proton gate at save
        # and silently landing the "tool" in the Library as a game.
        if not self.game and hasattr(self, "steam_combo") and not self._as_tool:
            _steam_appid = steam_appid_from_exe_path(path)
            if _steam_appid:
                # Refresh the combo from disk before comparing, so a game the
                # user installed after opening this dialog isn't missed. The
                # combo populate just reads the (tiny) .acf manifests, so the
                # cost is negligible. blockSignals avoids _on_steam_game_picked
                # firing mid-refresh and clobbering the name field.
                self.steam_combo.blockSignals(True)
                self._populate_steam_games()
                self.steam_combo.blockSignals(False)
                _match_idx = -1
                for i in range(self.steam_combo.count()):
                    if self.steam_combo.itemData(i) == _steam_appid:
                        _match_idx = i
                        break
                if _match_idx >= 0:
                    # Legit installed Steam game — switch to Steam importer + select it.
                    # The visible runner pills (Native/Proton/Import) are a separate
                    # button set from type_combo and the import sub-picker; they only
                    # restyle/switch when their own handler fires. So we drive the
                    # Import runner button directly (setChecked → its toggled handler
                    # does the full switch: runner page → Import,
                    # and calls _on_import_source_picked with the first sub-source).
                    # Then we force the Steam sub-source specifically and select the
                    # matching combo entry.
                    self._set_store_hint("")
                    _import_btn = next(
                        (_b for _b in getattr(self, "_runner_btns", [])
                         if _b.property("runnerValue") == "import"), None
                    )
                    if _import_btn is not None and _import_btn.isEnabled():
                        if _import_btn.isChecked():
                            # Already on Import — handler won't re-fire; switch
                            # sub-source manually.
                            self._on_import_source_picked("steam")
                        else:
                            _import_btn.setChecked(True)   # fires handler → import UI
                            self._on_import_source_picked("steam")  # force Steam sub-source
                    else:
                        # Import runner unavailable (Steam client not detected) —
                        # fall back to the combo/type_combo path so the entry is
                        # still selected even if the pills can't switch.
                        self._on_import_source_picked("steam")
                    self.steam_combo.setCurrentIndex(_match_idx)
                    self._on_steam_game_picked(_match_idx)
                    return True   # Steam takeover — caller should not run Proton follow-up
                # appid resolved but not in the user's library — Proton fallback.

        # Auto-fill name. Add: a re-Browse updates a name NAGO filled in, but
        # never one you typed. Edit: only an empty field is filled.
        # Store title first, then the install folder's name, then the exe's
        # (see name_from_path). _autofill_name never replaces a name you typed.
        self._autofill_name(result["name"] or name_from_path(path, _find_install_dir(path)))

        if result["store"] == "gog":
            # Genuinely a separate, correctly-classified game_type in this
            # data model — drives the runner badge, _find_install_dir's
            # walk-up, and a future re-enabled protonfix GOG-ID lookup. Not
            # interchangeable with plain Proton the way Epic is (which has
            # no game_type of its own, just a store flag). So: save it as
            # "gog" for real — but WITHOUT the disruptive UI flip a
            # dedicated "GOG" button used to cause (that button doesn't
            # exist anymore; today's "Import" means "pick an already-
            # tracked Heroic/Lutris install", not "I browsed a raw exe").
            # type_combo is set with signals blocked so _on_type_change
            # never fires — the visible runner picker and exe_store_row
            # stay exactly as they were. gog_exe_input/_gog_mode are kept
            # in sync silently too, since _save() reads the exe path from
            # there once kind == "gog".
            # Tool mode keeps the hint but never flips the type — kind must
            # stay "proton" or the is_tool gate fails at save and the tool
            # lands in the Library as a GOG game.
            #
            # WINDOWS_EXE_EXTS gate: the goggame breadcrumb says which STORE,
            # not which RUNTIME. GOG ships native Linux builds carrying the
            # same file, so flipping on the breadcrumb alone classed a Linux
            # binary as "gog" -> _is_proton_runtime -> launched under umu and
            # failed. Worse, this flip runs with signals blocked so the runner
            # pill kept showing "Native" while the DB stored "gog" — the UI
            # disagreed with the saved value and gave no sign of it.
            # _on_exe_picked has already set the pill from the same suffix a
            # few lines earlier; this check just stops that decision being
            # silently overwritten. The store hint below still fires either
            # way, and gog_id is still captured at save (see _save) so a
            # native GOG game keeps ludusavi --gog-id matching.
            if (not self.game and not self._as_tool
                    and Path(path).suffix.lower() in WINDOWS_EXE_EXTS):
                self.type_combo.blockSignals(True)
                self.type_combo.setCurrentIndex(2)  # gog
                self.type_combo.blockSignals(False)
                self._gog_mode = "browse"
                self.gog_exe_input.setText(path)
                self._gog_browse_name = result["name"] or name_from_path(path, _find_install_dir(path))
            self._set_store_hint("✓ GOG install detected")
        elif result["store"] == "egs":
            # Epic: stay on Proton
            self._set_store_hint("Epic Games Store install detected")
        else:
            # Neither store detected — clear a stale hint left over from a
            # previous browse (this was previously missing: re-browsing to a
            # plain exe after an Epic detection left the old hint stuck).
            self._set_store_hint("")

    def _save(self):
        name = clean_game_name(self.name_input.toPlainText())
        kind = self.type_combo.currentData()

        if kind == "steam":
            appid = self.steam_combo.currentData() or ""
            if not name or not appid:
                NAGOMessageBox.warning(self, "Missing Info",
                                    "Please pick a Steam game and provide a name.")
                return
            # We store the appid in exe_path for steam-type entries; launch handles it specially.
            exe_value = appid
        elif kind == "gog":
            if self._gog_mode == "browse":
                # Add: a browsed GOG install is shown in the ordinary exe field
                # (gog_exe_input is a hidden stub there), so read what you see
                # — an edit typed into the field after the browse counts.
                exe_value = (self.exe_input if not self.game
                             else self.gog_exe_input).text().strip()
            else:
                gog_data = self.gog_combo.currentData() or {}
                exe_value = gog_data.get("exe_path", "")
                if not exe_value and gog_data:
                    NAGOMessageBox.warning(
                        self, "Executable Not Found",
                        f"NAGO couldn't find {gog_data.get('name') or 'this game'}'s "
                        f"executable in its install folder"
                        + (f":\n{gog_data.get('install_path') or gog_data.get('install_dir')}"
                           if (gog_data.get('install_path') or gog_data.get('install_dir')) else ".")
                        + "\n\nAdd it with Proton \u25b8 Browse and pick the game's .exe instead.")
                    return
            if not name or not exe_value:
                NAGOMessageBox.warning(self, "Missing Info",
                                    "Please pick or browse a GOG game executable and provide a name.")
                return
        else:
            exe_value = self._active_exe_input().text().strip()
            if not name or not exe_value:
                NAGOMessageBox.warning(self, "Missing Info",
                                    "Please fill in name and executable path.")
                return

        # The executable has to exist. A typo, a folder, or an import whose exe
        # couldn't be resolved used to save fine and only fail at launch. Add
        # refuses; Edit asks, since an unmounted drive is a normal reason for
        # the file to be missing while you change other settings.
        if kind != "steam" and not Path(exe_value).is_file():
            if Path(exe_value).is_dir():
                _why = "is a folder, not an executable file"
            else:
                _why = "doesn't exist"
            if not self.game:
                NAGOMessageBox.warning(
                    self, "Executable Not Found",
                    f"This path {_why}:\n{exe_value}\n\nPick the {self._noun}'s "
                    f"executable with Browse.")
                return
            if NAGOMessageBox.question(
                    self, "Executable Not Found",
                    f"This path {_why}:\n{exe_value}\n\nSave anyway? (Fine if it's on a "
                    f"drive that isn't mounted right now.)") != QMessageBox.StandardButton.Yes:
                return

        # A GOG install with a native Linux build (Heroic platform "linux",
        # Minigalaxy's start.sh, a Lutris "linux" entry, or a browsed Linux
        # binary) is still a GOG game, but it runs natively — saving it as
        # "gog" sent start.sh through umu/Proton, which can't run it. Save it
        # as Native; gog_id is still recorded below for ludusavi matching.
        _gog_native = (kind == "gog"
                       and Path(exe_value).suffix.lower() not in WINDOWS_EXE_EXTS)
        if _gog_native:
            _NAGOLog.session(f"[add-game] '{name}': GOG Linux build — saved as Native")

        # GOG and Steam both run through Proton/umu machinery
        is_proton_like = kind in ("proton", "gog") and not _gog_native
        proton_path = self.proton_selector.selected_path() if is_proton_like else ""

        if is_proton_like:
            # Protonfix disabled (NAGO 04:20): never save a gameid. Store is purely
            # the origin label now — "gog" for GOG (drives the runner badge), "none"
            # for everything else (the store combo is hidden/disabled). No protonfix
            # combo precedence, no matcher read.
            final_store = "gog" if kind == "gog" else "none"  # (native GOG never gets here)
            umu_vals = {"enabled": True, "gameid": "", "store": final_store}
        else:
            umu_vals = {"enabled": False, "gameid": "", "store": "none"}

        # For DB storage, GOG is saved as game_type="proton" — same launch path,
        # just with store hardcoded to "gog".
        db_game_type = "native" if _gog_native else kind  # gog saved as "gog", not "proton"

        # ── Validate install_dir field (Add Game only) ───────────────────────
        if not self.game:
            if ((kind == "gog" and self._gog_mode == "browse")
                    or kind not in ("steam", "gog")):
                _id_chk = getattr(self, "_install_dir_input", None)
            else:
                _id_chk = None
            if _id_chk is not None and _id_chk.isVisibleTo(self):
                _id_val = _id_chk.text().strip()
                if not _id_val or not Path(_id_val).is_dir():
                    NAGOMessageBox.warning(self, "Missing Info",
                                           "Please set a valid game install folder.")
                    return

        # ── Duplicate check (Add flow only — editing an existing game is exempt) ──
        if not self.game:
            con = None
            try:
                con = db_con()
                dupe = con.execute(
                    "SELECT id FROM games WHERE exe_path=?",
                    (exe_value,)
                ).fetchone()
            finally:
                if con is not None:
                    con.close()
            if dupe:
                NAGOMessageBox.warning(
                    self, f"Duplicate {UTIL_NOUN}" if self._entity == "tool" else "Duplicate Game",
                    f'A {_util if self._entity == "tool" else self._entity} with the path "{exe_value}" is already in your '
                    f'{f"{UTIL_NOUN_PLURAL} list" if self._entity == "tool" else "library"}.'
                )
                return

        _JP_VARS = "LANG=ja_JP.UTF-8 LC_ALL=ja_JP.UTF-8 LANGUAGE=ja_JP"
        _raw_env = self.env_vars_input.text().strip()
        # Strip the JP locale tokens old builds baked into env_vars — but only
        # when all three are there, i.e. the string those builds wrote. A
        # LANG/LC_ALL/LANGUAGE you typed yourself is yours (Rule 12); this
        # used to delete it on every save.
        _jp_toks = _JP_VARS.split()
        _env_toks = set(_raw_env.split())
        if all(_t in _env_toks for _t in _jp_toks):
            for _tok in _jp_toks:
                _raw_env = re.sub(r'(?:^|\s)' + re.escape(_tok) + r'(?=\s|$)', ' ', _raw_env).strip()
        _vn_jp_locale = 1 if (
            (hasattr(self, "_vn_jp_locale_cb") and self._vn_jp_locale_cb.isChecked())
            or (self._inst_jp_locale_cb is not None and self._inst_jp_locale_cb.isChecked())
        ) else 0
        _use_wined3d  = 1 if (hasattr(self, "_use_wined3d_cb") and
                               self._use_wined3d_cb.isChecked()) else 0
        _use_wow64    = 1 if (hasattr(self, "_use_wow64_cb") and
                               self._use_wow64_cb.isChecked()) else 0
        _legacy_dx    = 1 if (hasattr(self, "_legacy_dx_cb") and
                               self._legacy_dx_cb.isChecked()) else 0
        # Wayland: if AI upscaling force-disabled the box, the checkbox reads off even
        # though the user's preference may be on. Persist the real preference — the
        # launch-time XWayland override still wins at runtime, so saving 1 here is safe
        # and means the setting isn't lost when upscaling is later turned off.
        # Similarly, if HDR force-enabled the box, persist the real preference so that
        # disabling HDR later doesn't permanently leave Wayland checked.
        if hasattr(self, "_use_wayland_cb"):
            _kind_now = self.type_combo.currentData()
            _ups_now  = bool(getattr(self, "_upscale_cb", None) and self._upscale_cb.isChecked())
            _hdr_now  = bool(getattr(self, "_hdr_cb",    None) and self._hdr_cb.isChecked())
            _gs_now   = bool(getattr(self, "_gamescope_cb", None) and self._gamescope_cb.isChecked())
            if _kind_now in ("proton", "gog") and (_ups_now or (_hdr_now and not _gs_now)):
                _use_wayland = 1 if getattr(self, "_wayland_user_pref", False) else 0
            else:
                _use_wayland = 1 if self._use_wayland_cb.isChecked() else 0
        else:
            _use_wayland = 0
        _no_esync     = 1 if (hasattr(self, "_no_esync_cb") and
                               self._no_esync_cb.isChecked()) else 0
        _no_fsync     = 1 if (hasattr(self, "_no_fsync_cb") and
                               self._no_fsync_cb.isChecked()) else 0
        _no_ntsync    = 1 if (hasattr(self, "_no_ntsync_cb") and
                               self._no_ntsync_cb.isChecked()) else 0
        _video_decode_mode = "winegstreamer" if (
            hasattr(self, "_use_gstreamer_cb") and self._use_gstreamer_cb.isChecked()
        ) else "default"

        # ── Resolve install_dir ───────────────────────────────────────────────
        # Steam: read installdir from appmanifest_APPID.acf via _resolve_game_folder.
        # GOG import mode: use install_path/install_dir from combo userData (Heroic/Lutris)
        #   if present, otherwise fall back to breadcrumb walk.
        # GOG browse, Proton, Native: read from field — if empty (user typed exe
        #   manually without Browse), auto-resolve now.
        if kind == "steam":
            _install_dir = _resolve_game_folder({"game_type": "steam", "exe_path": exe_value})
        elif kind == "gog" and not self.game and self._gog_mode != "browse":
            _gog_ud = self.gog_combo.currentData() or {}
            _install_dir = (
                _gog_ud.get("install_path") or
                _gog_ud.get("install_dir") or
                _find_install_dir(exe_value)
            )
        elif kind == "gog" and not self.game and self._gog_mode == "browse":
            _inp = getattr(self, "_install_dir_input", None)  # Add Game — same field as Native/Proton
            if _inp and not _inp.text().strip():
                self._auto_populate_install_dir(exe_value)
            _install_dir = _inp.text().strip() if _inp else _find_install_dir(exe_value)
        elif not self.game:
            # Native / Proton Add Game — read from field, auto-populate if empty
            _inp = getattr(self, "_install_dir_input", None)
            if _inp and not _inp.text().strip():
                self._auto_populate_install_dir(exe_value)
            _install_dir = _inp.text().strip() if _inp else _find_install_dir(exe_value)
        else:
            # Edit — read the field (kind-aware: gog has its own input);
            # empty field falls back to the heuristic, same as Add. This
            # replaces the old silent recompute that clobbered manual fixes.
            _inp = self._active_install_dir_input()
            _txt = _inp.text().strip() if _inp else ""
            _install_dir = _txt or (_find_install_dir(exe_value) if exe_value else "")

        _stored_rating = 0.0
        if self.game and self.game.get("id"):
            _rcon = None
            try:
                _rcon = db_con()
                _rrow = _rcon.execute("SELECT rating FROM games WHERE id=?",
                                      (self.game["id"],)).fetchone()
                _stored_rating = float((_rrow[0] if _rrow else 0) or 0)
            except Exception:
                _stored_rating = float(self.game.get("rating") or 0)
            finally:
                if _rcon is not None:
                    _rcon.close()

        self.result_data = {
            "name":                name,
            "exe_path":            exe_value,
            "game_type":           db_game_type,
            # is_tool: Edit PRESERVES the entry's stored value (no control in
            # Edit — conversions go through the card context menu). Add derives
            # it from tool mode (dialog opened from the Tools page), still
            # gated on proton at the save boundary as defence in depth.
            "is_tool":             (int(bool(self.game.get("is_tool", 0))) if self.game
                                    else (1 if (kind == "proton" and self._as_tool)
                                          else 0)),
            # use_comet: GOG-only. Gated at the save boundary as well as by the
            # checkbox's placement, so switching a saved GOG game to another
            # type can't leave a stale flag behind (same failure the Steam
            # stale-flag cleanup migration exists to undo).
            "use_comet":           (1 if (db_game_type == "gog"
                                          and self.use_comet_chk.isChecked())
                                    else 0),
            # use_nwjs: launch-path override, not a runner. Not cleared on a
            # type change like use_comet/steam_opts above — the checkbox only
            # exists for an entry whose folder has the MV/MZ layout, and
            # _refresh_nwjs_pill unticks it if that stops being true, so a
            # stale 1 can't survive. A stale 1 would be harmless anyway: the
            # launch path re-checks the runtime and falls back to Proton.
            "use_nwjs":            (1 if (hasattr(self, "_use_nwjs_cb")
                                          and self._use_nwjs_cb.isChecked()) else 0),
            # steam_opts: JSON of the Launch Options generator's controls.
            # Steam-only, and cleared on any other type so switching a Steam
            # entry to Proton can't leave a stale blob behind (same stale-flag
            # failure the Steam cleanup migration exists to undo). Inert either
            # way — nothing but the generator reads this column.
            "steam_opts":          (json.dumps(self._steam_opts_state(),
                                               separators=(",", ":"), sort_keys=True)
                                    if db_game_type == "steam" else ""),
            # Wine Prefix dropdown choice (Add/Edit Tool only). None when the
            # dropdown was never built (games) or is on its default "__new__"
            # — both cases mean "no explicit prefix-sharing choice was made,
            # leave prefix_path/prefix_owned exactly as today's logic already
            # handles them". Any other value is an absolute prefix path the
            # save handler should pin directly with prefix_owned=0.
            "_prefix_dropdown_choice": (
                self._prefix_combo.currentData()
                if (hasattr(self, "_prefix_combo") and self._entity == "tool"
                    and self._prefix_combo.currentData() not in (None, "__new__"))
                else None
            ),
            "proton_path":         proton_path,
            "umu_enabled":         1,  # unconditional for Proton
            "umu_gameid":          umu_vals["gameid"],
            "umu_store":           umu_vals["store"],
            "launch_args":         self.launch_args_input.text().strip(),
            "tool_dpi":            (self._tool_dpi_combo.currentData() or 0)
                                   if (hasattr(self, "_tool_dpi_combo")
                                       and self._entity == "tool") else 0,
            "env_vars":            _raw_env,
            "vn_jp_locale":        _vn_jp_locale,
            "use_wined3d":         _use_wined3d,
            "use_wow64":           _use_wow64,
            "legacy_dx":           _legacy_dx,
            "use_wayland":         _use_wayland,
            "no_esync":            _no_esync,
            "no_fsync":            _no_fsync,
            "no_ntsync":           _no_ntsync,
            "legacy_mediaconv":    0,   # column kept for old databases; unused
            "video_decode_mode":   _video_decode_mode,
            "pre_launch_cmd":      self.pre_launch_input.text().strip(),
            "post_exit_cmd":       self.post_exit_input.text().strip(),
            "auto_backup":         1 if (hasattr(self, "_bk_auto_cb") and self._bk_auto_cb.isChecked()) else 0,
            "use_ludusavi":        (1 if self._bk_use_ludusavi_cb.isChecked() else 0) if hasattr(self, "_bk_use_ludusavi_cb") else 1,
            # Steam games can't use any of HDR/gamescope/upscale — NAGO doesn't
            # own their launch path. If a user switched from Proton→Steam in the
            # dialog the checkboxes get hidden but their state would otherwise
            # leak through. Force-zero them here at the save boundary.
            #
            # Gamescope also has a "binary missing" path: when the dialog opens
            # with gamescope uninstalled we stash the DB value in
            # _gs_missing_pref and force the checkbox off. Honour that stash so
            # the user's preference isn't silently dropped on save.
            "gamescope_enabled":   0 if db_game_type == "steam" else (
                                   (1 if self._gs_missing_pref else 0)
                                   if hasattr(self, "_gs_missing_pref")
                                   else (
                                       (1 if getattr(self, "_gamescope_user_pref", False) else 0)
                                       if (bool(getattr(self, "_upscale_cb", None) and self._upscale_cb.isChecked()))
                                       else (1 if (hasattr(self, "_gamescope_cb") and self._gamescope_cb.isChecked()) else 0))),
            "pending_cover_path":  self._pending_cover_path,
            "upscale_enabled":     0 if db_game_type == "steam" else (
                                   (1 if self._ups_missing_pref else 0)
                                   if hasattr(self, "_ups_missing_pref")
                                   else (1 if (hasattr(self, "_upscale_cb") and self._upscale_cb.isChecked()) else 0)),
            "upscale_model":       (self._upscale_model_combo.currentData() if hasattr(self, "_upscale_model_combo") else "fast") or "fast",
            "upscale_crop":        self._upscale_crop_value() if hasattr(self, "_upscale_crop_edits") else "",
            "mangohud_enabled":    0 if db_game_type == "steam" else (
                                   (1 if self._mh_missing_pref else 0)
                                   if hasattr(self, "_mh_missing_pref")
                                   else (1 if (hasattr(self, "_mangohud_cb") and self._mangohud_cb.isChecked()) else 0)),
            # Combo selection survives setEnabled(False) — no missing-binary
            # stash needed the way mangohud_enabled above needs one, since
            # only a checkbox's checked-state gets force-cleared when the
            # MangoHud binary is missing, not the combo's currentData().
            "fps_limit":           (self._fps_limit_combo.currentData()
                                    if hasattr(self, "_fps_limit_combo") else 0) or 0,
            # No rating control in this dialog any more (see the runner row in
            # _build). Pass the stored value through so the UPDATE doesn't
            # zero it — read fresh, since the card's hover stars write the DB
            # directly and this dialog's game dict may predate that.
            "rating":              (getattr(self, "_rating_staged", _stored_rating)
                                    if getattr(self, "_rating_dirty", False)
                                    else _stored_rating),
            # Store page URL — prepend https:// when the user pasted a bare
            # domain. Empty stays empty (no store menu entry).
            "store_url":           (lambda _u: (f"https://{_u}" if _u and "://" not in _u else _u))(
                                   self.store_url_input.text().strip() if hasattr(self, "store_url_input") else ""),
            # Manually edited playtime (right-click on the Playtime stat).
            # Present in the dict ONLY when actually edited this session —
            # its absence tells the save path not to touch playtime at all,
            # so a running game's exit accounting can't be clobbered by a
            # stale dialog value.
            **({"playtime_minutes": self._pt_minutes_staged}
               if getattr(self, "_playtime_dirty", False) else {}),
            # No longer forced to 0 for steam — the flag now drives the
            # display-side HDR enable for Steam entries too (see _hdr_will_fire).
            "hdr_enabled":         (
                                   (1 if getattr(self, "_hdr_user_pref", False) else 0)
                                   if (bool(getattr(self, "_upscale_cb", None) and self._upscale_cb.isChecked()))
                                   else (1 if (hasattr(self, "_hdr_cb") and self._hdr_cb.isChecked()) else 0)),
            "hdr_monitor":         "*",
            "fsr4_upgrade":        "" if db_game_type == "steam" else (
                                   "1" if (hasattr(self, "_fsr4_cb") and self._fsr4_cb.isChecked())
                                   else ""),
            "fsr4_indicator":      0,  # HUD checkbox removed; column retained, always 0
            "optiscaler_dll":      "" if db_game_type == "steam" else (
                                   self._opti_setting_from_ui()
                                   if hasattr(self, "_opti_dll_combo") else ""),
            # Not gated on db_game_type: a GOG *Linux* build saves as "native"
            # (see the WINDOWS_EXE_EXTS gate in _scan_exe_for_store) but is
            # still a GOG game, and the id is what lets ludusavi match by
            # --gog-id instead of falling back to fuzzy name matching. The
            # scan returns "" for any folder without a goggame breadcrumb, so
            # non-GOG games are unaffected.
            "gog_id":              (scan_install_dir_for_store(exe_value).get("store_id", "")
                                    if exe_value else ""),
            "tmp_prefix_path":     str(self._tmp_prefix_path) if self._tmp_prefix_path else "",
            "install_dir":         _install_dir,
        }

        # Add Tool: installed into a temp prefix, then picked an existing prefix
        # in the dropdown. Run in Prefix now installs straight into a chosen
        # prefix, so this only happens when the dropdown changed AFTER an
        # install. Pinning the shared prefix silently used to orphan the temp
        # one with the tool's exe still inside it.
        _choice = self.result_data.get("_prefix_dropdown_choice")
        _tmp = self._tmp_prefix_path
        if (not self.game and _choice and _tmp is not None and Path(_tmp).exists()
                and _norm_prefix_path(_tmp) != _norm_prefix_path(_choice)):
            _exe_in_tmp = _path_within(exe_value, str(_tmp))
            if _exe_in_tmp:
                _box = NAGOMessageBox(
                    "warning", "Prefix Mismatch",
                    f"This {_util} was installed into a new prefix, but the Wine Prefix "
                    f"menu now points at an existing one.<br><br>"
                    f"Its executable is inside the new prefix, so it has to keep "
                    f"that prefix:<br><code>{_tmp}</code>",
                    parent=self, buttons=("Cancel", "Use New Prefix"),
                    default_button="Use New Prefix")
            else:
                _box = NAGOMessageBox(
                    "question", "Which Prefix?",
                    f"Something was installed into a new prefix, but the Wine Prefix "
                    f"menu now points at an existing one.<br><br>"
                    f"<b>New</b>: <code>{_tmp}</code><br>"
                    f"<b>Selected</b>: <code>{_choice}</code><br><br>"
                    f"Choosing the selected prefix moves the new one to the trash.",
                    parent=self, buttons=("Cancel", "Use New Prefix", "Use Selected"),
                    default_button="Use Selected")
            if not _box.exec() or _box.result_label() == "Cancel":
                return
            if _box.result_label() == "Use New Prefix":
                self.result_data["_prefix_dropdown_choice"] = None
            else:
                _how = _trash_or_delete_path(_tmp)
                _NAGOLog.session(f"[add-game] unused temp prefix removed ({_how}): {_tmp}")
                self._tmp_prefix_path = None
                self.result_data["tmp_prefix_path"] = ""

        # Banner art + framing (Edit only).
        self._v2_commit_banner()

        # Commit pending cover to DB before accept()
        gid = self.game.get("id")
        if self._pending_cover_path:
            con = None
            try:
                con = db_con()
                if self._pending_cover_path == "__cleared__":
                    if gid:
                        # Delete old cover file from disk before clearing DB
                        old_cover = self.game.get("cover_path", "")
                        if old_cover:
                            try:
                                p = Path(old_cover)
                                if p.exists() and ART_PATH in p.parents:
                                    p.unlink()
                            except Exception as e:
                                _NAGOLog.session(f"[warn] GameDialog._save: failed to delete old cover {old_cover}: {e}")
                        # Clear the DB column too — the file is gone, and the
                        # context-menu clear (_clear_cover_art) already does
                        # this; leaving a dead path here was asymmetric.
                        con.execute("UPDATE games SET cover_path='' WHERE id=?",
                                    (gid,))
                else:
                    p = Path(self._pending_cover_path)
                    if p.exists():
                        slug = slugify(self.game.get("name", "game") or
                                       self.name_input.toPlainText().strip() or "game")
                        final_id = gid or 0
                        final = ART_PATH / f"{slug}_{final_id}{p.suffix}"
                        if p != final:
                            p.rename(final)
                        if gid:
                            con.execute("UPDATE games SET cover_path=? WHERE id=?",
                                        (str(final), gid))
                        else:
                            # New game — _add_game will handle the DB write after insert
                            self.result_data["pending_cover_path"] = str(final)
                if gid:
                    con.commit()
            finally:
                if con is not None:
                    con.close()
            self._pending_cover_path = ""

        # If a cover download is still in flight, don't kill it — detach the
        # dialog's slot and hand the live worker to _add_game via result_data
        # so it can reconnect it once the new game ID is known.
        # If no download is in flight, teardown as normal.
        dw = self._dw
        try:
            still_running = dw is not None and dw.isRunning()
        except RuntimeError:
            # C++ object already deleted (worker finished and deleteLater fired)
            still_running = False
        if still_running:
            try:
                dw.cover_downloaded.disconnect(self._on_cover_downloaded)
            except (TypeError, RuntimeError):
                pass
            self.result_data["cover_worker"] = dw
            self._dw = None
        else:
            self._teardown_cover_worker()
        self.accept()

    def reject(self):
        """Clean up any pending cover — DB was never touched so nothing to restore.
        If a temporary prefix was created during Add Game, ask the user whether to keep it."""
        # An installer/exe running in the prefix blocks Cancel/Esc outright:
        # closing here would orphan the wine process with no Stop button left
        # anywhere, and the tmp-prefix prompt below could rmtree a prefix the
        # installer is actively writing into. Blocking (vs auto-terminate) is
        # deliberate — terminate_now() is async, and waiting on it inside
        # reject() would need re-entry handling for zero user benefit over
        # one click on the existing Stop button.
        try:
            _installing = (self._run_in_prefix_worker is not None and
                           self._run_in_prefix_worker.isRunning())
        except RuntimeError:
            _installing = False
        if _installing:
            NAGOMessageBox.warning(
                self, "Installer Still Running",
                f"An installer is still running in this {self._noun}'s prefix.\n\n"
                "Stop it first (the Stop button on the exe row), then close "
                "the dialog."
            )
            return
        # Stop any in-flight cover-download worker first so it can't fire into the
        # dialog as it tears down.
        self._teardown_cover_worker()
        self._v2_discard_banner()
        if self._pending_cover_path and self._pending_cover_path != "__cleared__":
            if Path(self._pending_cover_path).exists():
                Path(self._pending_cover_path).unlink(missing_ok=True)
        self._pending_cover_path = ""

        # Warn about orphaned tmp prefix
        if self._tmp_prefix_path and self._tmp_prefix_path.exists():
            box = NAGOMessageBox(
                "question",
                "Wine Prefix Created",
                f"A Wine prefix was created for this {self._noun} but the {self._noun} was not saved:\n\n"
                f"<code>{self._tmp_prefix_path}</code>\n\n"
                f"Delete it now, or keep it to reuse later?",
                parent=self,
                buttons=("Delete", "Keep"),
                default_button="Keep",
            )
            box.exec()
            if box.result_label() == "Delete":
                try:
                    _how = _trash_or_delete_path(self._tmp_prefix_path)
                    _NAGOLog.session(f"[add-game] cancelled Add: temp prefix removed ({_how}): {self._tmp_prefix_path}")
                except Exception as e:
                    _NAGOLog.session(f"[warn] GameDialog.reject: failed to delete tmp prefix {self._tmp_prefix_path}: {e}")
        self._tmp_prefix_path = None

        super().reject()
