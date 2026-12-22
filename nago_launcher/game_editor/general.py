"""Runner selection, name, playtime, and compatibility."""

import re

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QPainter, QPalette
from PyQt6.QtWidgets import (
    QDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton, QSizePolicy,
    QTextEdit, QVBoxLayout, QWidget,
)

from ..config import get_setting, read_config
from ..common import UTIL_NOUN
from .. import editor_data
from ..db import format_playtime
from ..theme import _current_theme, _light_tint, _t, _tint
from ..icons import ph_icon, store_icon
from ..widgets_base import _NAGODialog, NAGOCheckBox
from ..stores import (
    _is_heroic_installed, _is_lutris_installed, _is_minigalaxy_installed, _is_steam_installed,
    nwjs_runtime_ok,
)
from ..install_detect import _format_last_played
from ..launcher_import import launcher_utilities
from .. import tooltips as tips


class GameControls:
    def _build_runner_header(self, cur):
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
            # Store launchers installed as Utilities (Rockstar, Ubisoft, GOG
            # Galaxy, ...). Add Utility never imports, so it skips the scan.
            self._launcher_utils = ([] if self._entity == "tool"
                                    else launcher_utilities())
            _any_import_ok = (_steam_ok or _heroic_ok or _lutris_ok or _minigalaxy_ok
                              or bool(self._launcher_utils))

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
                        # The last source you imported from wins when it's
                        # still there.
                        _enabled = [b for b in self._import_src_btns if b.isEnabled()]
                        _last = read_config("last_import_source", "")
                        _first_enabled = next(
                            (b for b in _enabled if b.property("importValue") == _last),
                            _enabled[0] if _enabled else None,
                        )
                        if _first_enabled is not None:
                            self._on_import_source_picked(
                                _first_enabled.property("importValue")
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
                        tips.NO_LAUNCHER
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
                _btn.setParent(self._park)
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
            _si_color = _light_tint("#18181b") if _current_theme() == "light" else _tint("#ffffff")
            for _il, _iv, _svg_name, _idetected in _IMPORT_SOURCES:
                _ibtn = QPushButton(f"  {_il}")
                _ibtn.setIcon(store_icon(_svg_name, 18, _si_color))
                _ibtn.setCheckable(True)
                _ibtn.setEnabled(_idetected)
                _ibtn.setProperty("importValue", _iv)
                _ibtn.clicked.connect(
                    lambda _=False, v=_iv: self._on_import_source_picked(v)
                )
                _ibtn.setParent(self._park)
                self._import_src_btns.append(_ibtn)
            # One more per launcher Utility. Its value names the Utility's id,
            # since two Utilities can hold the same launcher.
            for _u in self._launcher_utils:
                _ibtn = QPushButton(f"  {_u['name']}")
                _ibtn.setCheckable(True)
                _ibtn.setProperty("importValue", f"utility:{_u['id']}")
                _ibtn.setProperty("importCount", _u["count"])
                _ibtn.clicked.connect(
                    lambda _=False, v=f"utility:{_u['id']}": self._on_import_source_picked(v)
                )
                _ibtn.setParent(self._park)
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
                    and nwjs_runtime_ok((get_setting("nwjs_path") or "").strip()))
            except Exception:
                _show_nwjs_badge = False

            runner_badge = QLabel(_runner_label)
            runner_badge.setStyleSheet(
                f"color: {_runner_fg}; background: {_runner_bg};"
                f"border-radius: 5px; padding: 2px 9px;"
                f"font-size: 13px; font-weight: 700;"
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
            f"font-size: 13px; font-weight: 700;"
        )
        self._nwjs_pill.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._nwjs_pill.setVisible(False)
        self._nwjs_pill.setParent(self._park)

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
        # Allow scrolling when a name wraps beyond the two visible lines.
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
        # Wrap visually but normalize pasted or typed line breaks to spaces.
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
        self.name_input.setParent(self._park)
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
                f"font-size: 13px; font-weight: 700;"
            )
            _nw_badge.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            _nw_badge.setToolTip(
                tips.NWJS_BADGE)
            _bb.addWidget(_nw_badge)
            _nw_badge.setVisible(_show_nwjs_badge)
            # Same height as the category badges they share the banner with
            # (catBadge is fixed at 24), so the row reads as one strip.
            for _b in (runner_badge, _nw_badge):
                _b.setFixedHeight(24)
                _b.setAlignment(Qt.AlignmentFlag.AlignCenter)
            # Keep category labels from squeezing the runner badges.
            _badge_box.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            self._runner_badge_box = _badge_box
            _badge_box.setParent(self._park)

    def _build_compatibility_controls(self):
        # ── Proton compatibility toggles ──────────────────────────────────────
        _vd_saved       = (self.game.get("video_decode_mode", "default") if self.game else "default") or "default"
        _wined3d_active = bool(self.game.get("use_wined3d",  0) if self.game else 0)
        _wow64_active   = bool(self.game.get("use_wow64",    0) if self.game else 0)

        self._use_gstreamer_cb = NAGOCheckBox("Force GStreamer")
        # These three depend on the Proton build (_sync_build_fixes). What you
        # chose is kept apart from what the switch shows.
        self._gstreamer_wanted = _vd_saved == "winegstreamer"
        self._use_gstreamer_cb.setChecked(self._gstreamer_wanted)
        self._use_gstreamer_cb.toggled.connect(
            lambda on: setattr(self, "_gstreamer_wanted", on))
        self._sdl_wanted = bool(self.game.get("sdl_input", 0) if self.game else 0)
        self._sdl_cb = NAGOCheckBox("SDL controllers")
        self._sdl_cb.setChecked(self._sdl_wanted)
        self._sdl_cb.toggled.connect(lambda on: setattr(self, "_sdl_wanted", on))
        self._use_wined3d_cb = NAGOCheckBox("wined3d")
        self._use_wined3d_cb.setChecked(_wined3d_active)
        self._use_wined3d_cb.setToolTip(tips.WINED3D)

        self._use_wow64_cb = NAGOCheckBox("wow64")
        self._use_wow64_cb.setChecked(_wow64_active)
        self._legacy_dx_cb = NAGOCheckBox("Legacy DirectX")
        self._legacy_dx_wanted = int((self.game.get("legacy_dx") if self.game else 0) or 0)
        self._legacy_dx_cb.setChecked(self._legacy_dx_wanted > 0)
        self._legacy_dx_cb.toggled.connect(self._on_legacy_dx_toggled)
        self._use_wow64_cb.setToolTip(tips.WOW64)

        self._use_wayland_cb = NAGOCheckBox("Wayland")
        self._use_wayland_cb.setChecked(self._display_prefs.wayland)
        self._use_wayland_cb.toggled.connect(lambda on: setattr(self._display_prefs, "wayland", on))

        _jp_active = bool(self.game.get("vn_jp_locale", 0) if self.game else 0)
        _no_fsync  = bool(self.game.get("no_fsync",     0) if self.game else 0)
        _no_ntsync = bool(self.game.get("no_ntsync",    0) if self.game else 0)

        self._vn_jp_locale_cb = NAGOCheckBox("Japanese locale")
        self._vn_jp_locale_cb.setChecked(_jp_active)
        self._vn_jp_locale_cb.setToolTip(tips.JP_LOCALE)

        self._no_fsync_cb = NAGOCheckBox("No fsync")
        self._no_fsync_cb.setChecked(_no_fsync)
        self._no_fsync_cb.setToolTip(tips.NO_FSYNC)

        self._no_ntsync_cb = NAGOCheckBox("No ntsync")
        self._no_ntsync_cb.setChecked(_no_ntsync)
        self._no_ntsync_cb.setToolTip(
            tips.NO_NTSYNC)

        for _w in (self._use_wayland_cb, self._use_wined3d_cb, self._use_wow64_cb,
                   self._use_gstreamer_cb, self._legacy_dx_cb, self._no_ntsync_cb,
                   self._sdl_cb, self._no_fsync_cb, self._vn_jp_locale_cb):
            _w.setParent(self._park)

    def _connect_wine_controls(self):
        # ── comet — GOG only ──────────────────────────────────────────────
        # comet is the Galaxy Communication Service, so it is meaningless for
        # native/Proton/Steam entries and for Tools.
        self.use_comet_chk = NAGOCheckBox("Use Comet")
        self.use_comet_chk.setChecked(bool((self.game or {}).get("use_comet", 0)))
        self.use_comet_chk.setToolTip(
            tips.COMET)
        self.use_comet_chk.setParent(self._park)
        # Launcher Utilities only; shown by edit.py's Launch page.
        self._open_with_nago_cb = NAGOCheckBox("Open when NAGO starts")
        self._open_with_nago_cb.setChecked(bool((self.game or {}).get("open_with_nago", 0)))
        self._open_with_nago_cb.setToolTip(tips.OPEN_WITH_NAGO)
        self._open_with_nago_cb.setParent(self._park)

        # Keep the original explanations when switching back from System Wine.
        self._wine_gated_toggles = [
            (self._no_fsync_cb,  self._no_fsync_cb.toolTip()),
            (self._no_ntsync_cb, self._no_ntsync_cb.toolTip()),
            (self._fsr4_cb,      self._fsr4_cb.toolTip()),
        ]

        self._use_wined3d_cb.toggled.connect(lambda _: self._sync_mangohud_state())

        def _sync_wine_toggle_state():
            self._sync_upscale_conflicts()
            self._sync_mangohud_state()
            self._sync_build_fixes()
            # Edit nav: Proton page off under NW.js, Fixes off under System
            # Wine (see _v2_sync_nav) — re-run it on every change.
            getattr(self, "_v2_sync_nav", lambda: None)()

        self._sync_wine_toggle_state = _sync_wine_toggle_state
        self.proton_selector.combo.currentIndexChanged.connect(
            lambda _idx: self._sync_wine_toggle_state())
        # Run once now — an existing Tool already saved with Wine selected must
        # open with these correctly disabled, not just after the next change.
        self._sync_wine_toggle_state()

    def _build_playtime_stats(self):
        """Build the Edit banner stats and stage changes until Save."""
        def _stat_widget(label: str, value: str) -> QWidget:
            w = QFrame()
            w.setObjectName("statWidget")
            w.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
            w.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
            wv = QVBoxLayout(w)
            wv.setContentsMargins(0, 0, 0, 0)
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
            try:
                _pt_minutes, _ls_minutes, _lp_raw = editor_data.playtime(_gid)
            except Exception:
                _pt_minutes = self.game.get("playtime_minutes", 0)
                _ls_minutes = self.game.get("last_session_minutes", 0)
                _lp_raw     = self.game.get("last_played", "")
        else:
            _pt_minutes = self.game.get("playtime_minutes", 0) if self.game else 0
            _ls_minutes = self.game.get("last_session_minutes", 0) if self.game else 0
            _lp_raw     = self.game.get("last_played", "") if self.game else ""
        _pt_text = format_playtime(_pt_minutes) or "—"
        _ls_text = format_playtime(_ls_minutes) if _ls_minutes else "—"
        _lp_text = _format_last_played(_lp_raw)

        stats_row = QWidget()
        stats_h = QHBoxLayout(stats_row)
        stats_h.setContentsMargins(0, 0, 0, 0)
        stats_h.setSpacing(20)
        # Playtime is manually editable via right-click (edit mode only).
        # The edited value is STAGED here and written to the DB only on
        # Save Changes; closing the dialog any other way discards it.
        self._pt_stat_widget = _stat_widget("Playtime", _pt_text)
        self._pt_minutes_staged = int(_pt_minutes or 0)
        self._playtime_dirty = False
        if self.game and self.game.get("id"):
            self._pt_stat_widget.setToolTip(tips.PLAYTIME)
            self._pt_stat_widget.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            self._pt_stat_widget.customContextMenuRequested.connect(self._edit_playtime_popup)
        stats_h.addWidget(self._pt_stat_widget)
        stats_h.addWidget(_stat_widget("Last session", _ls_text))
        _lp_widget = _stat_widget("Last played", _lp_text)
        _lp_exact = _format_last_played(_lp_raw, exact=True)
        if _lp_exact:
            _lp_widget.setToolTip(_lp_exact)
        stats_h.addWidget(_lp_widget)
        return stats_row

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
