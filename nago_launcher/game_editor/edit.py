"""Edit Game pages, section navigation and live status."""

import re
import subprocess
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QFont, QFontMetrics, QIcon
from PyQt6.QtWidgets import (
    QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton, QSizePolicy,
    QStackedWidget, QTextEdit, QVBoxLayout, QWidget,
)

from ..config import get_setting
from ..common import UTIL_NOUN
from .. import editor_data
from ..game_settings import FpsLimiter
from ..db import db_get_categories, db_get_game_categories
from ..gog import SYSTEM_WINE_SENTINEL
from ..theme import _t
from ..widgets_base import NAGOCheckBox, fit_whole_lines
from ..prefix import game_bin_folders
from ..tools import _per_game_shader_cache_on
from ..optiscaler import optiscaler_route
from ..proton import _COMBO_DETAIL_ROLE, _COMBO_SEP
from ..cards import StarRating
from ..combos import _AdaptiveStack, NAGOComboBox
from ..widgets import (
    add_section, section_divider, section_page, section_pane, section_title, _HeroBanner,
    _tight_btn, _v2_segbar, CategoryPillStrip, NAGOChoiceBar,
)
from .. import tooltips as tips
from .environment import dll_hint


class EditGameLayout:
    def _build_edit_sources(self, cur):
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
        self._inst_jp_locale_cb = None

        self.gog_combo.currentIndexChanged.connect(self._on_gog_game_picked)
        self._gog_picked_connected = True

        _EDIT_PAGE = {"native": 0, "proton": 0, "steam": 1, "gog": 2}
        self._src_stack.setCurrentIndex(_EDIT_PAGE.get(cur, 0))
        self._src_stack.setParent(self._park)
        # The install folder scopes Ludusavi and upscaler detection. Use the saved
        # path if available and infer it on save if blank.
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
        _inst_wrap.setParent(self._park)
        self._install_dir_widget = _inst_wrap
        # Wine Prefix dropdown — Edit Tool only, added below the (hidden)
        # install-dir row in the same card, per the Add-flow's equivalent.
        self._prefix_dropdown_widget = None
        if self._entity == "tool":
            self._prefix_dropdown_widget = self._build_prefix_dropdown_widget()
            self._prefix_dropdown_widget.setParent(self._park)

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
        if right is not None and getattr(right, "_fill", False):
            # A filling widget (the DLL hint) takes the label's place while
            # it shows: it hides the label itself (see dll_hint).
            head.addWidget(right, 1)
            right._field_label = lbl
            lbl.setMinimumHeight(26)    # the row keeps its height when they swap
            if hasattr(right, "_sync"):
                right._sync()
        else:
            head.addStretch(1)
            if right is not None:
                head.addWidget(right)
        v.addLayout(head)
        v.addWidget(widget)
        return box

    # Width of every switch-row dropdown on the Display tab: the span of the
    # two OptiScaler ini buttons below them (2 x _V2_PAIR_BTN_W + 8 px gap),
    # so dropdowns and button pairs share one right-hand column. 94, not a
    # round 100: the narrower column is what leaves room for the "Overlay"
    # switch beside the Frame limiter bar. Widen it and that label clips.
    _V2_PAIR_BTN_W = 94
    _V2_COMBO_W = 2 * _V2_PAIR_BTN_W + 8

    def _v2_row(self, cb, combo) -> QWidget:
        """Switch on the left, its value combo on the right."""
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(12)
        h.addWidget(cb, 1)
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
        h.addWidget(cb, 0, Qt.AlignmentFlag.AlignVCenter)
        h.addStretch(1)
        return w

    def _build_edit_v2(self, layout, cur: str):
        self._edit_v2 = True
        is_tool = self._entity == "tool"
        is_steam = cur == "steam"
        is_pg = cur in ("proton", "gog")
        self._build_edit_banner(layout)

        # ── Body: section bar + pane (horizontal tabs, full width) ──────────
        body = QWidget()
        bh = QVBoxLayout(body)
        bh.setContentsMargins(20, 12, 20, 14)
        bh.setSpacing(12)
        nav, nv = _v2_segbar()
        pane, pv = section_pane()
        self._v2_stack = QStackedWidget()
        pv.addWidget(self._v2_stack)
        bh.addWidget(nav, 0)
        bh.addWidget(pane, 1)
        layout.addWidget(body, 1)
        self._v2_nav = {}
        self._v2_pages = {}

        def _add(key, icon, label, page):
            self._v2_nav[key], self._v2_pages[key] = add_section(
                nv, self._v2_stack, icon, label, page, lambda: self._v2_go(key))

        self._build_game_page(_add, cur, is_steam, is_tool)
        self._build_proton_page(_add, is_pg, is_tool)
        self._build_display_page(_add, is_pg, is_steam, is_tool)
        self._build_launch_page(_add, cur, is_steam, is_tool)
        self._build_backup_page(_add, is_tool)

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
            self._st_output.setMinimumHeight(0)
            # Exactly six whole lines of its real font; anything longer
            # scrolls a line at a time, so a half-cut line never shows
            # (fit_whole_lines measures after the box is shown and styled —
            # measuring here, before the dialog's stylesheet reached it, came
            # out a few px off on some fonts and a 4th line peeked in).
            fit_whole_lines(self._st_output, 6)
            self._st_output.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
            self._st_output.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            _sh.addWidget(self._st_output, 1)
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
            # Hidden on the Save backups tab (_v2_go): backups don't touch the
            # launch line, and that tab needs the height for its save list.
            self._st_bar = _sw

        # ── Live status lines in the nav ────────────────────────────────────
        _watch_toggles = [getattr(self, n, None) for n in (
            "_hdr_cb", "_gamescope_cb", "_overlay_cb", "_use_wined3d_cb", "_fsr4_cb",
            "_upscale_cb", "_use_wayland_cb", "_bk_use_ludusavi_cb", "_bk_auto_cb",
            "_st_gamescope", "_st_mangohud", "_st_wow64", "_st_jp_locale",
            "_st_legacy_dx", "_legacy_dx_cb", "_st_opti_sw",
            "_st_no_esync", "_st_no_fsync", "_use_nwjs_cb", "use_comet_chk")]
        for _w in _watch_toggles:
            if _w is not None:
                _w.toggled.connect(lambda _c=False: self._v2_refresh_status())
        if getattr(self, "_opti_mode", None) is not None:
            self._opti_mode.changed.connect(lambda _i=0: self._v2_refresh_status())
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

    def _build_edit_banner(self, layout):

        self._banner = _HeroBanner()
        layout.addWidget(self._banner)

        # Name — same QTextEdit every caller already reads, restyled for the art.
        self._name_align = Qt.AlignmentFlag.AlignLeft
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

        _srow = self._build_playtime_stats()
        _srow.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        _bottom = QHBoxLayout()
        _bottom.setContentsMargins(0, 0, 0, 2)
        _bottom.setSpacing(12)
        _bottom.addWidget(_srow, 0, Qt.AlignmentFlag.AlignBottom)
        _bottom.addStretch(1)
        # Respect the library's Show rating setting. Stage edits until Save Changes.
        self._rating_staged = 0.0
        try:
            self._rating_staged = editor_data.rating(self.game.get("id"))
        except Exception:
            self._rating_staged = float(self.game.get("rating") or 0)
        self._rating_dirty = False
        self._v2_stars = StarRating(self._rating_staged, star_px=20)
        self._v2_stars.empty_color = "#8a8a94"

        def _on_v2_rating(v):
            self._rating_staged = float(v)
            self._rating_dirty = True
        self._v2_stars.rating_changed.connect(_on_v2_rating)
        self._v2_stars.setVisible(bool(get_setting("show_rating", self.config)))
        _bottom.addWidget(self._v2_stars, 0, Qt.AlignmentFlag.AlignBottom)
        self._banner.info_v.addLayout(_bottom)

        # Top-left: runner badge (+ NW.js) | categories.
        _top = self._banner.top_h
        _top.addWidget(self._runner_badge_box, 0, Qt.AlignmentFlag.AlignVCenter)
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

    def _build_game_page(self, _add, cur, is_steam, is_tool):
        # ── Game ────────────────────────────────────────────────────────────
        pg, v = section_page()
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
            self._use_nwjs_cb.setSwitch("Runs RPG Maker MV/MZ without Wine",
                                        label="NW.js runtime")
            v.addWidget(self._use_nwjs_cb)
        v.addWidget(self._store_hint_widget)
        v.addWidget(section_divider())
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

    def _build_proton_page(self, _add, is_pg, is_tool):
        # ── Proton (Proton/GOG games and tools) ─────────────────────────────
        if is_pg:
            pg, v = section_page()
            v.addWidget(self.proton_selector)
            self._v2_fixes_box = QWidget()
            fv = QVBoxLayout(self._v2_fixes_box)
            fv.setContentsMargins(0, 0, 0, 0)
            fv.setSpacing(12)
            fv.addWidget(section_divider())
            fv.addWidget(section_title("Fixes"))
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
                grid.addWidget(_cb, _i // 3, _i % 3, Qt.AlignmentFlag.AlignTop)
            fv.addLayout(grid)
            v.addWidget(self._v2_fixes_box)
            v.addStretch(1)
            _add("proton", "cpu", "Proton/Wine" if is_tool else "Proton", pg)

    def _build_display_page(self, _add, is_pg, is_steam, is_tool):
        # ── Display ─────────────────────────────────────────────────────────
        if not is_tool:
            pg, v = section_page()
            if is_steam:
                self._hdr_cb.setSwitch("")
                self._hdr_tooltip_base = tips.HDR_STEAM
                self._hdr_cb.setToolTip(self._hdr_tooltip_base)
                # One switch for both halves: the monitor (hdr_enabled) and the
                # generated launch line (_st_hdr). Either one on opens as on.
                if self._st_hdr.isChecked() and not self._hdr_cb.isChecked():
                    self._hdr_cb.setChecked(True)
                self._st_hdr.setChecked(self._hdr_cb.isChecked())
                self._hdr_cb.toggled.connect(self._st_hdr.setChecked)
                # Two rows on one grid: HDR | MangoHud + FPS cap, then
                # Gamescope | its size fields. The fields start where
                # MangoHud's switch does and the refresh-rate box sits under
                # the FPS cap (both 150 px), so the right side reads as one
                # column.
                self._st_mangohud.setSwitch(self._MH_DESC_OFF, label="MangoHud")
                self._st_fps_combo.setItemText(0, "No FPS cap")
                self._sync_mh_desc()
                self._st_gamescope.setSwitch("", label="Gamescope")
                _grid = QGridLayout()
                _grid.setContentsMargins(0, 0, 0, 0)
                _grid.setHorizontalSpacing(28)
                _grid.setVerticalSpacing(12)
                _grid.setColumnStretch(1, 1)
                # Top-aligned and not centred in its box, so its toggle lines
                # up with MangoHud's (whose label has a second line under it).
                self._hdr_cb.sw_centred = False
                _grid.addWidget(self._hdr_cb, 0, 0, Qt.AlignmentFlag.AlignTop)
                _grid.addWidget(self._v2_row(self._st_mangohud, self._st_fps_combo), 0, 1)
                # Narrower than the page's dropdown column: the caps are short
                # ("No FPS cap", "144"), and MangoHud's line needs the room.
                self._st_fps_combo.setFixedWidth(150)
                _grid.addWidget(self._st_gamescope, 1, 0, Qt.AlignmentFlag.AlignVCenter)
                _gs = QWidget()
                _gsh = QHBoxLayout(_gs)
                _gsh.setContentsMargins(0, 0, 0, 0)
                _gsh.setSpacing(8)
                for _e, _sep in ((self._st_gs_w, "×"), (self._st_gs_h, "@"), (self._st_gs_r, None)):
                    _e.setFixedHeight(32)
                    _e.setMinimumWidth(56)
                    _e.setAlignment(Qt.AlignmentFlag.AlignCenter)
                    _gsh.addWidget(_e, 1)
                    if _sep:
                        _sl = QLabel(_sep)
                        _sl.setObjectName("fieldHint")
                        _gsh.addWidget(_sl)
                self._st_gs_r.setFixedWidth(150)
                self._st_gs_r.setPlaceholderText("Hz")
                for _e in (self._st_gs_w, self._st_gs_h, self._st_gs_r):
                    _e.setEnabled(self._st_gamescope.isChecked())
                    self._st_gamescope.toggled.connect(_e.setEnabled)
                _grid.addWidget(_gs, 1, 1)
                v.addLayout(_grid)
            else:
                self._hdr_cb.setSwitch("")
                self._gamescope_cb.setSwitch("")
                self._overlay_cb.setSwitch("")
                if is_pg:
                    self._fsr4_cb.setSwitch("", label="FSR4 upgrade")
                self._fps_limit_combo.setItemText(0, "No FPS cap")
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
                v.addWidget(section_divider())
                # Frame limiter picks who caps; the Overlay switch before it
                # is only the HUD (MangoHud, whichever limiter). MangoHud
                # limiter with the overlay off still runs MangoHud hidden to
                # enforce the cap. Switch first (owner's call), then the bar:
                # together they span OptiScaler's selector below, so the outer
                # edges and the dropdown column line up (the inner dividers
                # don't). The switch gets its own blank-captioned field so
                # "Frame limiter" sits over the bar it names.
                _fps_row = QWidget()
                _fh = QHBoxLayout(_fps_row)
                _fh.setContentsMargins(0, 0, 0, 0)
                # 12 like the page's other gaps. It's tight: at 840 tall (no
                # scrollbar) the bar's minimum + switch leave about 4 px.
                _fh.setSpacing(12)
                _top = Qt.AlignmentFlag.AlignTop
                # The bar gives way, not the switch: squeezed, "Overlay" clipped
                # at 1.5x. Fixed follows the size hint once the theme's font
                # applies (a minimum width taken here would be measured too early).
                # Centred in a bar-high box, so it sits level with the bar's
                # middle (a checkbox stretched to that height paints ~3 px high).
                self._overlay_cb.setSizePolicy(QSizePolicy.Policy.Fixed,
                                               QSizePolicy.Policy.Preferred)
                _ov = QWidget()
                _ov.setFixedHeight(self._fps_limiter.sizeHint().height())
                _ovl = QHBoxLayout(_ov)
                _ovl.setContentsMargins(0, 0, 0, 0)
                _ovl.addWidget(self._overlay_cb, 0, Qt.AlignmentFlag.AlignVCenter)
                _fh.addWidget(self._v2_field(" ", _ov), 0, _top)
                # Native entries have only MangoHud, so the bar hides and the
                # caption would name nothing; a blank one keeps the rows level.
                _fh.addWidget(self._v2_field("Frame limiter" if is_pg else " ",
                                             self._fps_limiter), 1, _top)
                # Same height as the selector, so captions and bottoms line up.
                self._fps_limit_combo.setFixedWidth(self._V2_COMBO_W)
                self._fps_limit_combo.setFixedHeight(self._fps_limiter.sizeHint().height())
                _fh.addWidget(self._v2_field("Limit", self._fps_limit_combo), 0, _top)
                v.addWidget(_fps_row)
            # Steam only: there the line splits Gamescope from Upscaling. On
            # the other entries Frame limiter and OptiScaler read as one block of
            # selectors stacked to line up, and a line between them broke it.
            if is_steam:
                v.addWidget(section_divider())
            else:
                v.addSpacing(6)     # title sits nearer its own row than the one above
            _uh = QHBoxLayout()
            _uh.setContentsMargins(0, 0, 0, 0)
            _uh.addWidget(section_title("OptiScaler" if is_pg else "Upscaling"))
            _uh.addStretch(1)
            v.addLayout(_uh)
            if is_steam:
                self._st_fsr4_sw = NAGOCheckBox()
                self._st_fsr4_sw.setSwitch("Swaps FSR 3.1 for FSR 4", label="FSR4 upgrade")
                self._st_opti_sw.setSwitch("", label="OptiScaler")
                self._st_fsr4_sw.setToolTip(
                    tips.FSR4)
                self._v2_bind_steam_combo(self._st_fsr4_sw, self._st_fsr4_combo, "1")
                # FSR4, then OptiScaler + its dropdown, on one row — laid out
                # like HDR + MangoHud above. Toggles line up at the top (FSR4
                # has a second line under its label); the dropdown is 150 px
                # here so both fit.
                self._st_opti_sw.sw_centred = False
                _uo = QWidget()
                _uoh = QHBoxLayout(_uo)
                _uoh.setContentsMargins(0, 0, 0, 0)
                _uoh.setSpacing(28)
                _uoh.addWidget(self._st_fsr4_sw, 0, Qt.AlignmentFlag.AlignTop)
                _uoh.addWidget(self._v2_row(self._st_opti_sw, self._st_opti_combo), 1)
                self._st_opti_combo.setFixedWidth(150)
                v.addWidget(_uo)
            else:
                if is_pg:
                    # OptiScaler section: Off / NAGO / Proton + its load
                    # method on one row, OptiPatcher + the ini buttons on the
                    # next. Built like the Frame limiter row above (selector
                    # stretching, dropdown in the right-hand column), so the
                    # outer edges and the dropdowns line up. No captions: the
                    # section title says what it is. With OptiScaler off its
                    # rows grey out instead of hiding, so the page doesn't jump.
                    self._opti_patcher_cb.setSwitch("OptiScaler plugin: DLSS inputs "
                                                    "without spoofing", label="OptiPatcher")
                    _orow = QWidget()
                    _oh = QHBoxLayout(_orow)
                    _oh.setContentsMargins(0, 0, 0, 0)
                    _oh.setSpacing(12)
                    _omid = Qt.AlignmentFlag.AlignVCenter
                    _oh.addWidget(self._opti_mode, 1, _omid)
                    # The Proton tab's build decides whether Proton's
                    # OptiScaler can load: recheck the warning on a change.
                    self.proton_selector.combo.currentIndexChanged.connect(
                        lambda _i: self._refresh_opti_dll_states())
                    self._opti_dll_combo.setFixedWidth(self._V2_COMBO_W)
                    self._opti_dll_combo.setFixedHeight(self._opti_mode.sizeHint().height())
                    _oh.addWidget(self._opti_dll_combo, 0, _omid)
                    v.addWidget(_orow)
                    # The 12 px page gap reads cramped between two rows of
                    # 34 px boxes stacked in one column; 6 more gives air.
                    v.addSpacing(6)
                    _prow = QWidget()
                    _prh = QHBoxLayout(_prow)
                    _prh.setContentsMargins(0, 0, 0, 0)
                    _prh.setSpacing(8)
                    _prh.addWidget(self._opti_patcher_cb, 1,
                                   Qt.AlignmentFlag.AlignVCenter)
                    for _b in (self._opti_ini_edit_btn, self._opti_ini_reset_btn):
                        _b.setFixedWidth(self._V2_PAIR_BTN_W)
                        _prh.addWidget(_b, 0, Qt.AlignmentFlag.AlignVCenter)
                    v.addWidget(_prow)
                    v.addWidget(self._opti_warn_lbl)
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
                    tips.UPSCALE_MODEL)
                # In-game upscaling (FSR4 / OptiScaler) vs window upscaling
                # (rt-upscaler) — different kinds of tool, so a rule between.
                if is_pg:
                    v.addWidget(section_divider())
                # rt-upscaler block. Left column: the switch, and under it the
                # model dropdown stretched to the switch's own width (switch +
                # "AI window upscaling via XWayland"); the layout measures that at
                # runtime, so it follows the real font. Right column: the crop
                # boxes 2x2 in the dropdown column (_V2_COMBO_W), top/bottom on
                # the switch's row, left/right on the dropdown's. Rows 18 px
                # apart, the same as OptiScaler / OptiPatcher above (12 px page
                # gap + 6); both columns use it so the rows stay level.
                _W = self._V2_COMBO_W
                _cw = (_W - 6) // 2
                for _i, _e in enumerate(self._upscale_crop_edits):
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
                _lv.setSpacing(18)
                # Match the crop column width so the dropdown lines up with its fields.
                _lv.addWidget(self._v2_solo(self._upscale_cb))
                _lcol.setMinimumWidth(_W)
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
                _rv.setSpacing(18)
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
            _tl.addWidget(self._fsr_detect_lbl)
            v.addWidget(_tail, 1)
            _add("display", "monitor", "Display", pg)

    def _build_launch_page(self, _add, cur, is_steam, is_tool):
        # ── Launch ──────────────────────────────────────────────────────────
        pg, v = section_page()
        if is_steam:
            v.addWidget(section_title("Fixes"))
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
                grid.addWidget(_cb, _r, _cl, Qt.AlignmentFlag.AlignTop)
            v.addLayout(grid)
            v.addWidget(section_divider())
            _st_env_at = v.count()
            # Steam: NAGO knows only the install folder — look where an .exe is
            # (game_bin_folders).
            _idir = (self.game.get("install_dir") or "").strip()

            def _st_opti():
                # "auto" leaves protonfixes on its own default, dxgi.dll.
                _d = self._st_opti_value()
                return "dxgi" if _d == "auto" else _d[:-4] if _d.endswith(".dll") else _d
            _dh = dll_hint(
                self._st_env_input, lambda: game_bin_folders(_idir), _st_opti)
            self._st_opti_combo.currentIndexChanged.connect(_dh._sync)
            self._st_opti_sw.toggled.connect(_dh._sync)
            v.insertWidget(_st_env_at, self._v2_field("Environment variables",
                                                      self._st_env_input, _dh))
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
            _env_at = v.count()
            _dh = None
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
                    if not self._opti_on():
                        return ""
                    if optiscaler_route(self._opti_setting_from_ui())[0] == "proton":
                        return ""       # Proton's own OptiScaler, not NAGO's files
                    _pl = self._opti_plan_from_ui() or {}
                    return (self._opti_override_name(), bool(_pl.get("blocker")))
                _dh = dll_hint(self.env_vars_input, _exe_dir, _opti)
                self._active_exe_input().textChanged.connect(_dh._rescan)
                if cur == "gog":
                    self.gog_exe_input.textChanged.connect(_dh._rescan)
                    self.gog_combo.currentIndexChanged.connect(_dh._rescan)
                    self._gog_dll_rescan = _dh._rescan
                if getattr(self, "_install_dir_input", None) is not None:
                    self._install_dir_input.textChanged.connect(_dh._rescan)
                self._opti_mode.changed.connect(lambda _i=0: _dh._sync())
                self._opti_dll_combo.currentIndexChanged.connect(_dh._sync)
                # A different exe is a different game folder: re-check what
                # OptiScaler would find there (blocker, the game's own ASI
                # loader) — the warning and subtitle on the Display tab.
                _ore = lambda *_a: self._refresh_opti_dll_states()
                self._active_exe_input().textChanged.connect(_ore)
                if cur == "gog":
                    self.gog_exe_input.textChanged.connect(_ore)
                    self.gog_combo.currentIndexChanged.connect(_ore)
            v.insertWidget(_env_at, self._v2_field("Environment variables",
                                                   self.env_vars_input, _dh))
            # Footer, pinned to the card's bottom (the stretch goes above it):
            # GOG online, then the shader cache — each behind a separator, so
            # the text fields stay together at the top.
            v.addStretch(1)
            if cur == "gog" and not is_tool:
                v.addWidget(section_divider())
                self.use_comet_chk.setSwitch("Achievements, friends, invites",
                                             label="GOG online (comet)")
                v.addWidget(self.use_comet_chk)
            # Per-game shader cache (_game_shader_cache_dir): size + Clear.
            # Here rather than on Proton: native games have one too and no
            # Proton tab. Edit only, games only — Steam keeps its own, tools
            # get none.
            # Only while the Settings switch is on — off, there's no
            # per-game folder to size or clear.
            if self.game.get("id") and not is_tool and _per_game_shader_cache_on():
                v.addWidget(section_divider())
                v.addWidget(self._v2_field("Shader cache", self._build_shader_cache_row()))
        if is_steam:
            v.addStretch(1)
        _add("launch", "terminal-window", "Launch", pg)

    def _build_backup_page(self, _add, is_tool):
        # ── Save backups ────────────────────────────────────────────────────
        # Tools have no saves (ludusavi matches GAME titles) — the card is
        # built hidden for them, so no section either.
        if getattr(self, "_bk_card_frame", None) is not None and not is_tool:
            pg, v = section_page()
            _bf = self._bk_card_frame
            _bf.setObjectName("bkFlat")
            _bf.setStyleSheet("QFrame#bkFlat { background: transparent; border: none; }")
            _bf.layout().setContentsMargins(0, 0, 0, 0)
            _bf.layout().setSpacing(12)
            # No heading: the Manual / On exit tiles say what they are. (The
            # row stays for the "Not installed" pill; empty, it takes no room.)
            self._bk_title_lbl.hide()
            # Fills the page, so the save list gets every whole row that fits.
            _bf.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
            v.addWidget(_bf, 1)
            _add("backup", "floppy-disk", "Save backups", pg)

    def _v2_go(self, key: str):
        if key not in self._v2_pages:
            return
        self._v2_stack.setCurrentWidget(self._v2_pages[key])
        for k, it in self._v2_nav.items():
            it.setActive(k == key)
        if getattr(self, "_st_bar", None) is not None:
            self._st_bar.setVisible(key != "backup")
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
                if self._st_opti_value():
                    parts.append("OptiScaler")
            else:
                if on("_gamescope_cb"):
                    parts.append("Gamescope")
                _fps = self._fps_limit_combo.currentData() or 0
                if (self._limiter() == FpsLimiter.PROTON
                        and self._limiter_button(FpsLimiter.PROTON).isEnabled()):
                    parts.append(f"Proton · {_fps} FPS" if _fps else "Proton · No cap")
                elif _fps and self._fps_limit_combo.isEnabled():
                    parts.append(f"{_fps} FPS")
                if on("_overlay_cb") and self._overlay_cb.isEnabled():
                    parts.append("MangoHud")
                if on("_fsr4_cb") and kind in ("proton", "gog"):
                    parts.append("FSR4")
                if getattr(self, "_opti_mode", None) is not None and self._opti_on() \
                        and kind in ("proton", "gog"):
                    parts.append("OptiScaler (Proton)" if self._opti_proton() else "OptiScaler")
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

    def _open_install_dir(self):
        d = self._install_dir_input.text().strip()
        if not d:
            _exe = (self.game.get("exe_path") or "") if self.game else ""
            d = str(Path(_exe).parent) if _exe and "/" in _exe else ""
        if d and Path(d).is_dir():
            subprocess.Popen(["xdg-open", d])

    def _section_label(self, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setObjectName("cardTitle")
        return lbl
